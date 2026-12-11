"""智能体「做不到」的清单（规格 §8）：用户要的事注册表里没有，记下来，设置页「智能体」一节看、清。

settings 目录的 agent-cannot.json：{"version":1,"items":[{id(12 位十六进制), at, ask(≤300), why(≤120), alt(≤120), count}]}
- 同一件事（ask 去掉空白、取前 60 字，一样）再记一次：count 加一，不新增。
- 最多 200 条，满了丢最旧的。
- 只记用户说的话和一句原因，不记文章内容。
"""
from __future__ import annotations

import os
import re
import time
import uuid
from typing import Optional

from core import tag_chats

NAME = "agent-cannot.json"
ASK_MAX, WHY_MAX, ALT_MAX = 300, 120, 120
ITEMS_MAX = 200
KEY_CHARS = 60
ID_RE = re.compile(r"[0-9a-f]{12}")


class CannotError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def path() -> str:
    return os.path.join(tag_chats.settings_dir(), NAME)


def _clip(s, n: int) -> str:
    return re.sub(r"\s+", " ", s).strip()[:n] if isinstance(s, str) else ""


def _key(ask: str) -> str:
    return re.sub(r"\s+", "", ask)[:KEY_CHARS]


def _items(data: dict) -> list:
    raw = data.get("items")
    return [x for x in raw if isinstance(x, dict) and isinstance(x.get("id"), str)] if isinstance(raw, list) else []


def _fail(e) -> CannotError:
    return CannotError(str(e), 503)


def load() -> list[dict]:
    try:
        data = tag_chats.read_store(path())[0] or {}
    except OSError as e:
        raise _fail(e) from e
    return _items(data)


def record(ask: str, why: str = "", alt: str = "", now: Optional[float] = None) -> Optional[dict]:
    """记一条。ask 是空的不记，返回 None。写不进去抛 CannotError（调用方一般忽略）。"""
    ask = _clip(ask, ASK_MAX)
    if not ask:
        return None
    why, alt = _clip(why, WHY_MAX), _clip(alt, ALT_MAX)
    now = time.time() if now is None else now
    out: dict = {}

    def change(data):
        items = _items(data)
        key = _key(ask)
        for x in items:
            if _key(str(x.get("ask") or "")) == key:
                x["count"] = int(x.get("count") or 1) + 1
                x["at"] = now
                if why:
                    x["why"] = why
                if alt:
                    x["alt"] = alt
                out["item"] = x
                break
        else:
            x = {"id": uuid.uuid4().hex[:12], "at": now, "ask": ask, "why": why, "alt": alt, "count": 1}
            items.append(x)
            out["item"] = x
        data["items"] = items[-ITEMS_MAX:]
    try:
        tag_chats.update_store(path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise _fail(e) from e
    return out["item"]


def remove(item_id: str) -> bool:
    if not isinstance(item_id, str) or not ID_RE.fullmatch(item_id):
        raise CannotError("id 写法不对")
    out = {"n": 0}

    def change(data):
        items = _items(data)
        data["items"] = [x for x in items if x["id"] != item_id]
        out["n"] = len(items) - len(data["items"])
    try:
        tag_chats.update_store(path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise _fail(e) from e
    return out["n"] > 0


def clear() -> int:
    out = {"n": 0}

    def change(data):
        out["n"] = len(_items(data))
        data["items"] = []
    try:
        tag_chats.update_store(path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise _fail(e) from e
    return out["n"]
