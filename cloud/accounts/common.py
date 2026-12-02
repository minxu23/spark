"""账号各模块共用的小工具：时间、随机 id、秘密值的哈希、邮箱规整、审计记录。

秘密值（令牌、邀请码）用 SHA-256 存：它们本身是 128 位以上的随机数，不怕穷举，不用慢哈希。
按哈希查库是等值查找；查到以后再用 hmac.compare_digest 核对一次。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from typing import Optional

ADMIN_ACTOR = "admin-cli"
MAX_EMAIL = 254
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s.]+$")


class EmailError(ValueError):
    pass


def now(value: Optional[int] = None) -> int:
    return int(time.time()) if value is None else int(value)


def new_id() -> str:
    return secrets.token_hex(16)


def secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def same_hash(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("ascii"), b.encode("ascii"))


def normalize_email(email: str) -> str:
    """去两头空白、转小写。格式明显不对时抛 EmailError。"""
    if not isinstance(email, str):
        raise EmailError("邮箱要是文字")
    text = email.strip().lower()
    if len(text) > MAX_EMAIL or not _EMAIL.match(text):
        raise EmailError("邮箱格式不对")
    return text


def audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", detail: str = "",
          at: Optional[int] = None) -> None:
    """记一条审计。调用方保证 detail 里没有密码、令牌、邀请码。要在调用方的事务里调。"""
    conn.execute("INSERT INTO audit_log (at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
                 (now(at), actor, action, target, detail))
