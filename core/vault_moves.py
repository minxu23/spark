"""笔记库搬家的别名表（docs/笔记库分层方案.md §3.3）：旧路径 → 新路径。

迁移工具（tools/relayout_vault.py，第 6 批）写 ~/.spark/state/vault-moves.json（GitHub 镜像里另有一份
Spark/.moves.json，给出门的手机读）：

    {"version": 1, "moved_at": "2026-12-..",
     "prefixes": {"Spark/信息跟进/": "Spark/信息/", "Spark/a16z - Videos/": "Spark/播客/a16z Podcast/", …},
     "files": {"output/x.md": "Spark/报告/洞察分析/20261015 主题/x.md", …},
     "trashed": ["Spark/a16z/"],
     "rewritten": {"Spark/播客/a16z Podcast/notes/x.md": {"before": ["<旧 SHA-256>"], "after": "<新 SHA-256>"}}}

- prefixes：旧前缀 → 新前缀，按最长匹配（resolve_moved）。
- files：单个文件的旧路径 → 新路径，精确对照（docs/output目录整理方案.md §2.2、§4.1：报告是一个个文件换路径，
  前缀写法表达不了）。每一步先查 files（整条路径相等，按 NFC），对不上再按前缀换；换完接着查，最多 MAX_CHAIN 步。
  老服务、老手机只取认识的键，files 被跳过（Swift 端 VaultMoves.parse 同样只取认识的键）。
- trashed：进了废纸篓的前缀（trashed）。发到这里的修改回 gone，不重建。
- rewritten：迁移时内容改过的文件（新路径）：改前、改后的 SHA-256（同 sync_apply.sha，跟 bases 一个写法）。
  手机带着改前的指纹当基准来改时认作同一版（rewritten_from，接在 sync_apply.same_version 里）。

路径都相对笔记库根目录（「Spark/…」）。没有这张表（迁移前）、读不出来、格式不对：都当空表，行为跟原来一样。
表一直留着，不过期。这个模块只读，不写（写是迁移工具的事）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from typing import Optional

MOVES_NAME = "vault-moves.json"            # 在 SPARK_HOME/state/ 下
MIRROR_REL = "Spark/.moves.json"           # GitHub 镜像、数据线里给手机的那一份（迁移工具写，第 6 批）
VERSION = 1
MAX_CHAIN = 8                              # 搬过几次家时一路换下去，最多换这么多次（防环）

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_CACHE: dict[str, tuple] = {}              # 路径 → (记号, 表)
_CACHE_LOCK = threading.Lock()


def moves_path() -> str:
    from core import paths
    return os.path.join(paths.spark_home(), "state", MOVES_NAME)


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _prefix_ok(p) -> bool:
    """一个前缀：相对笔记库、以「/」结尾、不带空段和「.」「..」段。"""
    if not isinstance(p, str) or not p.endswith("/") or p.startswith("/") or "\\" in p:
        return False
    parts = p[:-1].split("/")
    return all(x and x not in (".", "..") for x in parts)


def _file_ok(p) -> bool:
    """一个文件路径：相对笔记库、不以「/」开头或结尾、不带空段和「.」「..」段。"""
    if not isinstance(p, str) or not p or p.startswith("/") or p.endswith("/") or "\\" in p:
        return False
    return all(x and x not in (".", "..") for x in p.split("/"))


def empty() -> dict:
    return {"version": VERSION, "moved_at": "", "prefixes": {}, "files": {}, "trashed": [], "rewritten": {}}


def normalize(raw) -> dict:
    """读进来的表 → 整理过的表。认不出的项丢掉；整个不对就是空表。"""
    out = empty()
    if not isinstance(raw, dict):
        return out
    if isinstance(raw.get("moved_at"), str):
        out["moved_at"] = raw["moved_at"][:40]
    prefixes = raw.get("prefixes")
    if isinstance(prefixes, dict):
        out["prefixes"] = {_nfc(k): _nfc(v) for k, v in prefixes.items()
                           if _prefix_ok(k) and _prefix_ok(v) and _nfc(k) != _nfc(v)}
    files = raw.get("files")
    if isinstance(files, dict):
        out["files"] = {_nfc(k): _nfc(v) for k, v in files.items()
                        if _file_ok(k) and _file_ok(v) and _nfc(k) != _nfc(v)}
    trashed = raw.get("trashed")
    if isinstance(trashed, list):
        out["trashed"] = sorted({_nfc(p) for p in trashed if _prefix_ok(p)})
    rewritten = raw.get("rewritten")
    if isinstance(rewritten, dict):
        for k, v in rewritten.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            before = [b for b in v.get("before") or [] if isinstance(b, str) and _HEX64.match(b)] \
                if isinstance(v.get("before"), list) else []
            after = v.get("after")
            if before and isinstance(after, str) and _HEX64.match(after):
                out["rewritten"][_nfc(k)] = {"before": before, "after": after}
    return out


def load(path: Optional[str] = None) -> dict:
    """别名表（整理过的）。没有、读不出来都当空表。按文件的大小、修改时刻、inode 缓存。"""
    path = path or moves_path()
    try:
        st = os.stat(path)
    except OSError:
        return empty()
    stamp = (st.st_size, st.st_mtime_ns, st.st_ino)
    with _CACHE_LOCK:
        hit = _CACHE.get(path)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            table = normalize(json.load(f))
    except (OSError, ValueError):
        table = empty()
    with _CACHE_LOCK:
        _CACHE[path] = (stamp, table)
    return table


def is_empty(table: dict) -> bool:
    return not (table.get("prefixes") or table.get("files") or table.get("trashed") or table.get("rewritten"))


def _match(rel: str, prefixes) -> Optional[str]:
    """rel 落在哪个前缀下（最长的那个）；rel 正好是前缀去掉末尾「/」（文件夹本身）也算。"""
    best = None
    for p in prefixes:
        if (rel.startswith(p) or rel + "/" == p) and (best is None or len(p) > len(best)):
            best = p
    return best


def resolve_moved(rel: str, table: Optional[dict] = None) -> str:
    """旧路径 → 新路径（相对笔记库）。不在表里的原样返回。文件夹本身（不带末尾「/」）也换，换完也不带「/」。
    每一步先查 files 精确对照（整条路径相等），对不上再按前缀（最长的）换；换完接着查，最多 MAX_CHAIN 步（防环）。
    比较按 NFC（手机交来的可能是 NFD）；没换的原样返回（不改写法）。"""
    if not isinstance(rel, str) or not rel:
        return rel
    table = load() if table is None else table
    prefixes = table.get("prefixes") or {}
    files = table.get("files") or {}
    if not prefixes and not files:
        return rel
    cur = _nfc(rel)
    changed = False
    for _ in range(MAX_CHAIN):
        if cur in files:
            cur = files[cur]
            changed = True
            continue
        p = _match(cur, prefixes)
        if p is None:
            break
        new = prefixes[p]
        cur = new[:-1] if cur + "/" == p else new + cur[len(p):]
        changed = True
    return cur if changed else rel


def trashed(rel: str, table: Optional[dict] = None) -> bool:
    """rel 在进了废纸篓的前缀下（含文件夹本身）。"""
    if not isinstance(rel, str) or not rel:
        return False
    table = load() if table is None else table
    return bool(table.get("trashed")) and _match(_nfc(rel), table["trashed"]) is not None


def rewritten_from(rel: str, base: str, current_sha: str, table: Optional[dict] = None) -> bool:
    """手机改的是迁移改写前那一版（base 是改前的 SHA-256）、电脑上这篇迁移后没再改过（现在是改后那版）：算同一版。"""
    if not isinstance(rel, str) or not base or not current_sha:
        return False
    table = load() if table is None else table
    entry = (table.get("rewritten") or {}).get(_nfc(rel))
    return bool(entry) and base in entry["before"] and entry["after"] == current_sha


def resolve_abs(full: str, root: str, table: Optional[dict] = None) -> str:
    """绝对路径版的 resolve_moved：full 在笔记库 root 里才换；不在、没换的原样返回。"""
    if not full or not root:
        return full
    root_real = os.path.realpath(root)
    try:
        rel = os.path.relpath(os.path.abspath(full), root_real)
    except ValueError:
        return full
    if rel == "." or rel.startswith(".."):
        return full
    rel = rel.replace(os.sep, "/")
    new = resolve_moved(rel, table)
    return full if new == rel else os.path.join(root_real, *new.split("/"))


def public(table: Optional[dict] = None) -> Optional[dict]:
    """GET /api/v1/sync/tree 回答里的 moves 字段：整张表；空表返回 None（不带这个字段，跟原来一样）。"""
    table = load() if table is None else table
    return None if is_empty(table) else table
