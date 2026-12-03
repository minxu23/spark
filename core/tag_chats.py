"""标签整理对话的存放（复盘页「主题」的「和智能体一起整理」，逻辑在 core/tag_organize.py）。

存在设置目录（core.settings.settings_path() 的同级）的 tag-organize-chats.json，不放进笔记库，
不跟着数据线、GitHub 同步到手机：

    {"version": 1,
     "last_purge": 上次清理的时刻（秒）,
     "chats": [{"id": 32 位十六进制, "created_at": 秒, "updated_at": 最后一条消息的时刻,
                "messages": [{"role": "user", "text": "…", "at": 秒},
                             {"role": "assistant", "text": "…", "at": 秒,
                              "plans": [{"id": 12 位十六进制, "instruction": {...} 或 null,
                                         "status": "pending|applied|undone|dismissed|invalid",
                                         "op": 操作记录 id, "error": "…", "raw": "…"}]}]}]}

自动清理是用户明确要的按时间清除，只作用于这个文件：读的时候（列表、取一段、追加、改指令状态）一律不认最后一条消息
早于 7 天前的对话；读对话列表时，离上次清理满 7 天，就把它们从文件里去掉，再记下这次清理的时刻。操作记录（tag-organize-log.json，撤销用）不跟着清。
手动清除一段、清除全部也是改写这个文件，不删任何文件。

坏文件（不是 UTF-8、不是合法 JSON、顶层不是对象）：读的时候当空的；写的时候先改名挪到 .bad-<时间>.json 再写新的
（同 core/tags._set_aside），不删。版本号更高：读当空的，写拒绝。update_store 也给操作记录用。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Callable, Optional

from core import atomic

CHATS_NAME = "tag-organize-chats.json"
VERSION = 1
PURGE_EVERY = 7 * 24 * 3600   # 两次自动清理至少隔这么久
KEEP_FOR = 7 * 24 * 3600      # 最后一条消息早于这么久以前的对话，自动清理时去掉
CHAT_ID_RE = re.compile(r"[0-9a-f]{32}")
PLAN_ID_RE = re.compile(r"[0-9a-f]{12}")
TITLE_CHARS = 40

_LOCK = threading.RLock()


class StoreError(ValueError):
    pass


def settings_dir() -> str:
    from core import settings
    return os.path.dirname(settings.settings_path())


def chats_path() -> str:
    return os.path.join(settings_dir(), CHATS_NAME)


# ---------------------------------------------------------------- 通用：读、加锁读改写

def read_store(path: str) -> tuple[Optional[dict], str]:
    """(内容, 状态)。状态：""（正常或没有文件，没有文件时内容是 None）、"bad"、"newer"。读不出来（权限之类）抛 OSError。"""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None, ""
    except UnicodeDecodeError:
        return None, "bad"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "bad"
    if not isinstance(data, dict):
        return None, "bad"
    if "version" in data and (type(data["version"]) is not int or data["version"] != VERSION):
        return None, "newer"
    return data, ""


def _set_aside(path: str) -> str:
    stem = path[:-len(".json")] if path.endswith(".json") else path
    stamp = time.strftime("%Y%m%d-%H%M%S")   # 时间只用来起名
    bad, n = f"{stem}.bad-{stamp}.json", 2
    while os.path.exists(bad):
        bad, n = f"{stem}.bad-{stamp}-{n}.json", n + 1
    os.rename(path, bad)
    return bad


def update_store(path: str, change: Callable[[dict], object]):
    """加锁：读 → change(内容) 就地改、返回结果 → 原子写回。坏文件先挪开再写；版本更高或读不出来不写，抛 StoreError。"""
    with _LOCK:
        try:
            data, state = read_store(path)
        except OSError as e:
            raise StoreError(f"{os.path.basename(path)} 读不出来，没有写：{e}") from e
        if state == "newer":
            raise StoreError(f"{os.path.basename(path)} 是更新版本的 Spark 写的，这个版本不改它")
        data = data if data is not None else {}
        result = change(data)
        data["version"] = VERSION
        try:
            if state == "bad":
                _set_aside(path)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            atomic.write_json(path, data, indent=1)
        except OSError as e:
            raise StoreError(f"{os.path.basename(path)} 写不进去：{e.strerror or e}") from e
        return result


def _load(path: str) -> dict:
    try:
        return read_store(path)[0] or {}
    except OSError:
        return {}


# ---------------------------------------------------------------- 对话

def _chats(data: dict) -> list[dict]:
    raw = data.get("chats")
    return [c for c in raw if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("messages"), list)] \
        if isinstance(raw, list) else []


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _title(chat: dict) -> str:
    first = next((m.get("text") for m in chat["messages"] if isinstance(m, dict) and m.get("role") == "user"), "")
    text = re.sub(r"\s+", " ", str(first or "")).strip()
    return text[:TITLE_CHARS] + ("…" if len(text) > TITLE_CHARS else "")


def _purge(data: dict, now: float) -> int:
    """满 7 天没清理过：去掉最后一条消息早于 now-7 天的对话，记下这次清理的时刻。返回去掉了几段。"""
    chats = _chats(data)
    keep = [c for c in chats if _num(c.get("updated_at")) >= now - KEEP_FOR]
    data["chats"] = keep
    data["last_purge"] = now
    return len(chats) - len(keep)


def _fresh(chats: list[dict], now: float) -> list[dict]:
    """没超龄的对话：最后一条消息不早于 now-7 天。读的时候一律按它过滤（超龄的不显示、取不到、不能追加），
    落盘清理按 PURGE_EVERY 做，两次清理之间超龄的对话也不会再露出来。"""
    return [c for c in chats if _num(c.get("updated_at")) >= now - KEEP_FOR]


def _purge_due(data: dict, now: float) -> bool:
    last = data.get("last_purge")
    return not isinstance(last, (int, float)) or isinstance(last, bool) or now - last >= PURGE_EVERY


def list_chats(now: Optional[float] = None) -> list[dict]:
    """对话列表，最近的在前：[{id, created_at, updated_at, title, messages}]。离上次清理满 7 天时先清理一次。"""
    now = time.time() if now is None else now
    path = chats_path()
    data = _load(path)
    try:
        state = read_store(path)[1]
    except OSError:
        state = ""
    if (data or state == "bad") and _purge_due(data, now):
        data = update_store(path, lambda d: (_purge(d, now), d)[1])
    rows = [{"id": c["id"], "created_at": _num(c.get("created_at")), "updated_at": _num(c.get("updated_at")),
             "title": _title(c), "messages": len(c["messages"])} for c in _fresh(_chats(data), now)]
    return sorted(rows, key=lambda r: (-r["updated_at"], r["id"]))


def check_chat_id(chat_id) -> str:
    if not isinstance(chat_id, str) or not CHAT_ID_RE.fullmatch(chat_id):
        raise StoreError("对话 id 写法不对")
    return chat_id


def check_plan_id(plan_id) -> str:
    if not isinstance(plan_id, str) or not PLAN_ID_RE.fullmatch(plan_id):
        raise StoreError("指令 id 写法不对")
    return plan_id


def get_chat(chat_id: str, now: Optional[float] = None) -> Optional[dict]:
    """一段对话；没有或已经超龄（最后一条消息早于 7 天前）都返回 None。"""
    check_chat_id(chat_id)
    now = time.time() if now is None else now
    return next((c for c in _fresh(_chats(_load(chats_path())), now) if c["id"] == chat_id), None)


def new_plan_id() -> str:
    return uuid.uuid4().hex[:12]


def append_turn(chat_id: Optional[str], user_text: str, reply: str, plans: list[dict],
                now: Optional[float] = None) -> str:
    """记一轮：用户的话 + 智能体的回复和指令。chat_id 为空时新建一段对话。返回对话 id。"""
    now = time.time() if now is None else now
    if chat_id is not None:
        check_chat_id(chat_id)

    def change(data):
        chats = _chats(data)
        data["chats"] = chats
        if chat_id is None:
            chat = {"id": uuid.uuid4().hex, "created_at": now, "updated_at": now, "messages": []}
            chats.append(chat)
        else:
            chat = next((c for c in _fresh(chats, now) if c["id"] == chat_id), None)
            if chat is None:
                raise StoreError("找不到这段对话（可能已经清除了）")
        chat["messages"] += [{"role": "user", "text": user_text, "at": now},
                             {"role": "assistant", "text": reply, "at": now, "plans": plans}]
        chat["updated_at"] = now
        return chat["id"]
    return update_store(chats_path(), change)


def _find_plan(chat: dict, plan_id: str) -> Optional[dict]:
    for m in chat["messages"]:
        if isinstance(m, dict) and isinstance(m.get("plans"), list):
            for p in m["plans"]:
                if isinstance(p, dict) and p.get("id") == plan_id:
                    return p
    return None


def get_plan(chat_id: str, plan_id: str, now: Optional[float] = None) -> dict:
    check_plan_id(plan_id)
    chat = get_chat(chat_id, now)
    if chat is None:
        raise StoreError("找不到这段对话（可能已经清除了）")
    plan = _find_plan(chat, plan_id)
    if plan is None:
        raise StoreError("这段对话里没有这条指令")
    return dict(plan)


def set_plan(chat_id: str, plan_id: str, now: Optional[float] = None, **fields) -> dict:
    """改一条指令的状态、操作记录 id、指令本身。不改对话的 updated_at（那是最后一条消息的时刻）。超龄的对话取不到。"""
    check_chat_id(chat_id)
    check_plan_id(plan_id)
    now = time.time() if now is None else now

    def change(data):
        chat = next((c for c in _fresh(_chats(data), now) if c["id"] == chat_id), None)
        plan = _find_plan(chat, plan_id) if chat else None
        if plan is None:
            raise StoreError("找不到这条指令（对话可能已经清除了）")
        plan.update(fields)
        return dict(plan)
    return update_store(chats_path(), change)


def clear_chat(chat_id: str) -> bool:
    """清除一段对话（改写文件，去掉这一段）。返回原来有没有。"""
    check_chat_id(chat_id)

    def change(data):
        chats = _chats(data)
        data["chats"] = [c for c in chats if c["id"] != chat_id]
        return len(data["chats"]) != len(chats)
    return update_store(chats_path(), change)


def clear_all() -> int:
    """清除全部对话（改写文件成空列表）。返回清掉了几段。"""
    def change(data):
        n = len(_chats(data))
        data["chats"] = []
        return n
    return update_store(chats_path(), change)
