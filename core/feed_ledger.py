"""信息文章（Spark/信息跟进/<订阅>/x.md）在处理记录（<订阅>/.manifest.json）里的那一行：查、删除时标上、放回原处时恢复、
改名或重写摘要后更新行里存的标题和摘要。

行里的 entry.title、summary 是建这一行时写进去的，简报、复盘、标签、手机书架都在读；文件头才是准的，这里只顺手跟上。
删除后的一行写成 ok: false、no_content: true、deleted: true（apps/summit2md/tracking.find_new 不再列出，
手机只为 ok 的行建条目），entry、summary 留着，relative_path 挪到 deleted_path，放回原处时挪回来。

每次写都拿着处理记录的锁（core/manifest.manifest_lock）重读一遍再改，存走 core/manifest.save(ledger=True)（原子写）。
批量任务手里那份是任务开始时读的旧副本：别的写入方存之前以磁盘上的 deleted 行为准（core/manifest.adopt_disk_deleted），
旧副本盖不回去。行的格式见 docs/处理记录格式.md。
"""
from __future__ import annotations

import os
import time
from typing import Optional

from core import manifest as core_manifest

DELETED_NOTE = "删掉了（移进了废纸篓），不再列进新内容"


def _load(folder: str) -> Optional[dict]:
    """拿着锁时读处理记录；没有这个文件返回 None。读不出来抛 core/manifest.ManifestCorrupt（不拿空的盖掉）。"""
    if not os.path.exists(core_manifest.path(folder)):
        return None
    return core_manifest.load(folder)


def _find(rows: dict, name: str, key: str = "relative_path") -> Optional[str]:
    for eid, row in rows.items():
        if isinstance(row, dict) and row.get(key) == name:
            return eid
    return None


def row_for(folder: str, name: str) -> Optional[dict]:
    """folder：订阅文件夹的绝对路径；name：文件名（处理记录里的 relative_path，删掉的按 deleted_path 找）。
    返回这一行的副本（带 id 键），没有返回 None。"""
    with core_manifest.manifest_lock(folder):
        manifest = _load(folder)
    if manifest is None:
        return None
    rows = manifest["entries"]
    eid = _find(rows, name) or _find(rows, name, "deleted_path")
    return dict(rows[eid], id=eid) if eid else None


def is_deleted(folder: str, eid: str) -> bool:
    """磁盘上的处理记录里这一条标着删掉了。读不出来当没删。"""
    with core_manifest.manifest_lock(folder):
        try:
            manifest = _load(folder)
        except core_manifest.ManifestCorrupt:
            return False
    row = (manifest or {}).get("entries", {}).get(eid)
    return isinstance(row, dict) and row.get("deleted") is True


def mark_deleted(folder: str, name: str) -> bool:
    """文件已经移进废纸篓：这一行标成删掉了。处理记录里没有这篇（或已经标过）返回 False。"""
    with core_manifest.manifest_lock(folder):
        manifest = _load(folder)
        if manifest is None:
            return False
        rows = manifest["entries"]
        eid = _find(rows, name)
        if eid is None:
            return False
        row = rows[eid]
        row.update(ok=False, no_content=True, deleted=True, deleted_path=name, relative_path=None,
                   error=DELETED_NOTE, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        core_manifest.save(folder, manifest, ledger=True)
        return True


def revive(folder: str, name: str) -> bool:
    """放回原处（文件已经建回来）：标着删掉了、deleted_path 是 name 的那一行恢复成 ok。没有这样的行返回 False。"""
    with core_manifest.manifest_lock(folder):
        manifest = _load(folder)
        if manifest is None:
            return False
        rows = manifest["entries"]
        eid = _find(rows, name, "deleted_path")
        if eid is None or rows[eid].get("deleted") is not True:
            return False
        row = rows[eid]
        for key in ("no_content", "deleted", "deleted_path"):
            row.pop(key, None)
        row.update(ok=True, error=None, relative_path=name, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        core_manifest.save(folder, manifest, ledger=True)
        return True


def patch_cache(folder: str, name: str, title: Optional[str] = None, summary: Optional[dict] = None) -> bool:
    """改名、重写摘要以后跟上行里存的标题（entry.title）、摘要（summary 的 tldr、body，别的键不动）。
    没有这一行、或者什么都没变返回 False。"""
    with core_manifest.manifest_lock(folder):
        manifest = _load(folder)
        if manifest is None:
            return False
        rows = manifest["entries"]
        eid = _find(rows, name)
        if eid is None:
            return False
        row = rows[eid]
        before = repr(row)
        if title is not None and isinstance(row.get("entry"), dict):
            row["entry"]["title"] = title
        if summary is not None:
            cached = dict(row["summary"]) if isinstance(row.get("summary"), dict) else {}
            for key in ("tldr", "body"):
                if isinstance(summary.get(key), str):
                    cached[key] = summary[key]
            row["summary"] = cached
        if repr(row) == before:
            return False
        core_manifest.save(folder, manifest, ledger=True)
        return True


def patch_file(full: str, title: Optional[str] = None, summary: Optional[dict] = None) -> bool:
    """同 patch_cache，按文章文件的绝对路径找。只是跟上缓存：处理记录写不进去不算失败（文章已经改好了）。"""
    full = os.path.realpath(full)
    try:
        return patch_cache(os.path.dirname(full), os.path.basename(full), title=title, summary=summary)
    except (OSError, core_manifest.ManifestCorrupt):
        return False
