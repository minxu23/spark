"""智能体的名字（docs/方案-Spark智能体与折叠综述.md 第 1.2 节）：默认叫 Spark，用户可以改，所有设备共用一个。

存在笔记库的 Spark/.agent.json（点开头，Obsidian 里看不到，跟着同步走）：

    {"version": 1, "name": "Spark"}

名字：空白压成一个空格、去掉首尾后 1–NAME_MAX 个字（按 Python 的字符数，即 Unicode 码点）；不能有控制字符、
双向控制符（U+202A–202E、U+2066–2069）和零宽字符（U+200B–200F、U+FEFF）。
不合格、没有文件、坏文件、版本更高：读成 DEFAULT_NAME。写的时候坏文件先挪开再写（core/tag_chats.update_store），不删；
版本更高的不盖。文件里别的键原样留着。
"""

from __future__ import annotations

import os
import re

from core import tag_chats, vault

NAME = ".agent.json"
DEFAULT_NAME = "Spark"
NAME_MAX = 12


# 名字里不许有的看不见的字：双向控制符（U+202A–202E、U+2066–2069）、零宽字符（U+200B–200F、U+FEFF）
_INVISIBLE = frozenset([chr(c) for c in range(0x202A, 0x202F)] + [chr(c) for c in range(0x2066, 0x206A)]
                       + [chr(c) for c in range(0x200B, 0x2010)] + ["\ufeff"])


class ProfileError(ValueError):
    pass


def profile_path(root: str = "") -> str:
    return os.path.join(root or vault.vault_root(), vault.SPARK_DIRNAME, NAME)


def clean_name(raw) -> str:
    """合格的名字；不合格是空串。"""
    if not isinstance(raw, str):
        return ""
    n = re.sub(r"\s+", " ", raw).strip()
    if not n or len(n) > NAME_MAX or any(ord(c) < 32 or ord(c) == 127 or c in _INVISIBLE for c in n):
        return ""
    return n


def load_name(root: str = "") -> str:
    try:
        data, state = tag_chats.read_store(profile_path(root))
    except OSError:
        return DEFAULT_NAME
    if state or not data:
        return DEFAULT_NAME
    return clean_name(data.get("name")) or DEFAULT_NAME


def set_name(name, root: str = "") -> str:
    """改名，返回存下的名字。不合格、写不进去抛 ProfileError。名字没变不写文件、不排同步。"""
    n = clean_name(name)
    if not n:
        raise ProfileError(f"名字要 1 到 {NAME_MAX} 个字")
    path = profile_path(root)
    try:
        data, state = tag_chats.read_store(path)
    except OSError:
        data, state = None, ""
    if not state and data and data.get("name") == n:
        return n

    def change(d):
        d["name"] = n
    try:
        tag_chats.update_store(path, change)
    except tag_chats.StoreError as e:
        raise ProfileError(str(e)) from e
    try:
        from core import vault_events
        vault_events.notify("agent_profile", "edit")   # 只排同步，别的设备拿到新名字
    except Exception:  # noqa: BLE001
        pass
    return n
