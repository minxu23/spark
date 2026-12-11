"""来源的显示名（rename_source）。规格 §6.4。只改显示名，不改文件夹名。

settings_dir()/source-names.json：{"version":1,"items":{"<NFC rel>":"新名"}}。不在笔记库，不同步。
list_sources 的 name 优先取这里，folder 给原文件夹名。
"""
from __future__ import annotations

import os
import unicodedata
from typing import Optional

from core import tag_chats

NAME = "source-names.json"
NAME_MAX = 60


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def path(base: Optional[str] = None) -> str:
    return os.path.join(base or tag_chats.settings_dir(), NAME)


def load(base: Optional[str] = None) -> dict[str, str]:
    """{rel: 显示名}。读不出来、坏了：当空。"""
    try:
        data = tag_chats.read_store(path(base))[0] or {}
    except OSError:
        return {}
    items = data.get("items")
    return {_nfc(k): v for k, v in items.items() if isinstance(k, str) and isinstance(v, str) and v} \
        if isinstance(items, dict) else {}


def check(name) -> str:
    if not isinstance(name, str):
        raise ValueError("名称要是文字")
    n = name.strip()
    if not n or len(n) > NAME_MAX:
        raise ValueError(f"名称要 1 到 {NAME_MAX} 个字")
    if "/" in n or "\\" in n or any(ord(c) < 32 or ord(c) == 127 for c in n):
        raise ValueError("名称不能含 / 和换行")
    return n


def set_name(rel: str, name: Optional[str], base: Optional[str] = None) -> Optional[str]:
    """name 为 None 或空：删这一项。返回原来的值（没有是 None）。写不进去抛 tag_chats.StoreError。"""
    out: dict = {}
    key = _nfc(rel)

    def change(data):
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        out["old"] = items.get(key)
        if name:
            items[key] = name
        else:
            items.pop(key, None)
        data["items"] = items
    tag_chats.update_store(path(base), change)
    return out["old"]
