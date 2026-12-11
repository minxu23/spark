"""用户自选的来源图标（覆盖表）。规格 §6.4。

目录：settings_dir()/source-icons/（不在笔记库，不同步，不在缓存目录，清缓存冲不掉）。
- index.json：{"version":1,"items":{"<NFC rel>":{"file":"<sha20>.png","svg":"<sha20>.svg","source":"generated","candidate":"c1","at":秒}}}
- <sha20>.png、<sha20>.svg
- .removed/：clear_icon 挪走的文件，最多 50 个，再多把最旧的移进 macOS 废纸篓。
icon_v = int(at * 1000)。每次改动 at 一定比旧的大，所以 icon_v 一定变。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import unicodedata
from typing import Optional

from core import atomic, tag_chats

REMOVED_KEEP = 50
_LOCK = threading.RLock()


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def icons_dir(base: Optional[str] = None) -> str:
    """base 是设置目录；不给就用 settings_dir()（测试里设 SPARK_SETTINGS 或传临时目录）。"""
    return os.path.join(base or tag_chats.settings_dir(), "source-icons")


def _index_path(base=None) -> str:
    return os.path.join(icons_dir(base), "index.json")


def load(base: Optional[str] = None) -> dict:
    """{rel: entry}。文件没有或坏了：当空（坏的挪边，不动抓来的封面）。"""
    path = _index_path(base)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") if isinstance(data, dict) else None
        if isinstance(items, dict):
            return {_nfc(k): v for k, v in items.items() if isinstance(v, dict)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _set_aside(path)
    return {}


def _set_aside(path: str) -> None:
    try:
        os.replace(path, f"{path}.bad-{int(time.time())}")
    except OSError:
        pass


def _save(items: dict, base=None) -> None:
    os.makedirs(icons_dir(base), exist_ok=True)
    atomic.write_json(_index_path(base), {"version": 1, "items": items}, indent=2)


def png_path(rel: str, base: Optional[str] = None) -> Optional[str]:
    e = load(base).get(_nfc(rel))
    return _file(e, "file", base)


def _file(entry, key, base) -> Optional[str]:
    name = entry.get(key) if isinstance(entry, dict) else None
    if not isinstance(name, str) or not name or "/" in name or name.startswith("."):
        return None
    p = os.path.join(icons_dir(base), name)
    return p if os.path.isfile(p) else None


def covered(base: Optional[str] = None) -> set[str]:
    return {k for k, e in load(base).items() if _file(e, "file", base)}


def versions(base: Optional[str] = None) -> dict[str, int]:
    return {k: int(float(e.get("at") or 0) * 1000) for k, e in load(base).items() if _file(e, "file", base)}


def get(rel: str, base: Optional[str] = None) -> Optional[dict]:
    e = load(base).get(_nfc(rel))
    return dict(e) if e else None


def put(rel: str, png: bytes, svg: str, candidate: str, base: Optional[str] = None,
        now: Optional[float] = None) -> tuple[Optional[dict], dict]:
    """写文件和条目。返回 (旧条目或 None, 新条目)。"""
    rel = _nfc(rel)
    sha = hashlib.sha256(png).hexdigest()[:20]
    d = icons_dir(base)
    with _LOCK:
        os.makedirs(d, exist_ok=True)
        for name, data in ((sha + ".png", png), (sha + ".svg", svg.encode("utf-8"))):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                _write_bytes(p, data)
        items = load(base)
        before = items.get(rel)
        at = max(time.time() if now is None else now, float((before or {}).get("at") or 0) + 0.001)
        after = {"file": sha + ".png", "svg": sha + ".svg", "source": "generated", "candidate": candidate, "at": at}
        items[rel] = after
        _save(items, base)
    return (dict(before) if before else None), after


def _write_bytes(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def restore(rel: str, entry: Optional[dict], base: Optional[str] = None, now: Optional[float] = None) -> None:
    """条目放回 entry（None 表示没有覆盖）。at 取比现在大的，让客户端的 icon_v 变。"""
    rel = _nfc(rel)
    with _LOCK:
        items = load(base)
        cur = items.get(rel)
        if entry is None:
            items.pop(rel, None)
        else:
            at = max(time.time() if now is None else now, float((cur or {}).get("at") or 0) + 0.001)
            items[rel] = dict(entry, at=at)
        _save(items, base)


def remove(rel: str, base: Optional[str] = None, now: Optional[float] = None) -> Optional[dict]:
    """删条目，文件挪进 .removed/。返回 {"entry", "moved": {"file": 新名, "svg": 新名}}；本来就没有返回 None。"""
    rel = _nfc(rel)
    d = icons_dir(base)
    with _LOCK:
        items = load(base)
        entry = items.pop(rel, None)
        if entry is None:
            return None
        rd = os.path.join(d, ".removed")
        os.makedirs(rd, exist_ok=True)
        stamp = str(int((time.time() if now is None else now) * 1000))
        moved = {}
        for key in ("file", "svg"):
            src = _file(entry, key, base)
            if src and not _used_elsewhere(items, entry[key]):
                dst = f"{stamp}-{entry[key]}"
                shutil.move(src, os.path.join(rd, dst))
                moved[key] = dst
        _save(items, base)
        _trim_removed(rd)
    return {"entry": entry, "moved": moved}


def _used_elsewhere(items: dict, name: str) -> bool:
    return any(isinstance(e, dict) and name in (e.get("file"), e.get("svg")) for e in items.values())


def unremove(rel: str, rec: dict, base: Optional[str] = None, now: Optional[float] = None) -> None:
    """撤销 remove：文件挪回，条目放回。"""
    d = icons_dir(base)
    rd = os.path.join(d, ".removed")
    for key, name in (rec.get("moved") or {}).items():
        src = os.path.join(rd, name)
        orig = rec["entry"].get(key)
        if os.path.isfile(src) and orig and not os.path.exists(os.path.join(d, orig)):
            shutil.move(src, os.path.join(d, orig))
    restore(rel, rec["entry"], base, now)


def _trim_removed(rd: str) -> None:
    files = [os.path.join(rd, n) for n in os.listdir(rd) if os.path.isfile(os.path.join(rd, n))]
    if len(files) <= REMOVED_KEEP:
        return
    files.sort(key=lambda p: (os.path.getmtime(p), p))
    for p in files[:len(files) - REMOVED_KEEP]:
        try:
            from core import remote_tasks
            remote_tasks._to_trash(p, "edit")      # 进 macOS 废纸篓，不直接删
        except Exception:  # noqa: BLE001  进不了废纸篓就留着，宁可多一个文件
            pass
