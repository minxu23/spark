"""统一写盘：整批操作写文章都走这里（规格 §6.3）。

顺序：路径检查（realpath 在 Spark/ 下、不在保险箱、没有点开头的段）→ 拿 clips.DOC_LOCK → 读、核对 expect（改前全文的 sha256）
→ journal=True 时先记迁移记录和标签改写账（记不上就一篇都不改）→ 原子写（保留修改时间）→ 重写索引 → 通知。
备注写入 journal=False：不记 rewritten 账，也不写标签改写账（备注不是「某一版」的一部分）。
"""
from __future__ import annotations

import hashlib
import os
from typing import Optional

from core import clips, layout, vault

WRITE_MAX = 200


class WriteError(Exception):
    """整批写不了（记账失败等）。一篇都没改。"""


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_path(root: str, rel: str) -> Optional[str]:
    """rel 相对 Spark/。返回绝对路径；不在 Spark/ 下、在保险箱里、有点开头的段、是符号链接、不是文件都返回 None。"""
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p]
    if not parts or any(p.startswith(".") for p in parts) or layout.is_vault_rel("/".join(parts)):
        return None
    root = root or vault.vault_root()
    spark = os.path.realpath(os.path.join(root, vault.SPARK_DIRNAME))
    full = os.path.join(spark, *parts)
    if os.path.islink(full) or not os.path.isfile(full):
        return None
    if not os.path.realpath(full).startswith(spark + os.sep):
        return None
    return full


def write_batch(root: str, edits: list[dict], *, journal: bool = False, source: str = "",
                kind: str = "edit") -> dict:
    """edits：[{path: 相对 Spark/, new: 新全文, expect: 改前全文的 sha256（可不给）, delta: 标签改写账用的 {add, remove},
    rec: 原样带回的记录}]。返回 {"done": [rec 或 {path}], "skipped": [{path, reason}]}。
    source 不空就在写完后发 vault_events（kind 默认 edit）。"""
    from tools import migrate_times
    root = root or vault.vault_root()
    done: list[dict] = []
    skipped: list[dict] = []
    if len(edits) > WRITE_MAX:
        raise WriteError(f"一次最多改 {WRITE_MAX} 篇")
    with clips.DOC_LOCK:
        todo: list[tuple[dict, str, str]] = []
        for e in edits:
            full = safe_path(root, e["path"])
            if not full:
                skipped.append({"path": e["path"], "reason": "路径不在笔记库里，或者是符号链接"})
                continue
            try:
                with open(full, "rb") as f:
                    old = f.read().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                skipped.append({"path": e["path"], "reason": "读不出来（或者不是 UTF-8）"})
                continue
            if e.get("expect") and sha(old) != e["expect"]:
                skipped.append({"path": e["path"], "reason": "刚才又被改过，这篇没改"})
                continue
            todo.append((e, full, old))
        if not todo:
            return {"done": done, "skipped": skipped}
        if journal:
            from core import tag_organize
            vr = {f"{vault.SPARK_DIRNAME}/{e['path']}": (old, e["new"]) for e, _f, old in todo}
            tag_organize._journal(root, vr)
            tag_organize._record_rewrites([(f"{vault.SPARK_DIRNAME}/{e['path']}", old, e["new"], e.get("delta") or {})
                                           for e, _f, old in todo])
        for e, full, _old in todo:
            try:
                migrate_times._write_keep_times(full, e["new"])
            except OSError as err:
                skipped.append({"path": e["path"], "reason": f"写不进去：{err}"})
                continue
            done.append(e.get("rec") or {"path": e["path"]})
        folders = {clips.clip_folder(f"{vault.SPARK_DIRNAME}/{e['path']}") for e, _f, _o in todo}
        for folder in sorted(folders - {""}):
            try:
                clips.rebuild_index(root, folder)
            except OSError:
                pass
    if done and source:
        try:
            from core import vault_events
            vault_events.notify(source, kind)
        except Exception:  # noqa: BLE001  通知发不出去不影响写
            pass
    return {"done": done, "skipped": skipped}
