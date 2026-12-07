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
import unicodedata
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


# Unicode 的 Default_Ignorable_Code_Point（DerivedCoreProperties.txt）：显示时看不见的字符。
# 昵称和推荐附言都拒收（invisible_char）。Cf、Cn 类另外照查。
DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164),
    (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)
_HIDDEN_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")   # 控制、格式（零宽、双向）、代理、私用、未分配、换行


def invisible_char(c: str) -> bool:
    """看不见或不该出现在一行文字里的字符：Default_Ignorable_Code_Point，或 Cc、Cf、Cs、Co、Cn、Zl、Zp 类。"""
    cp = ord(c)
    if any(lo <= cp <= hi for lo, hi in DEFAULT_IGNORABLE):
        return True
    return unicodedata.category(c) in _HIDDEN_CATEGORIES


def audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", detail: str = "",
          at: Optional[int] = None) -> None:
    """记一条审计。调用方保证 detail 里没有密码、令牌、邀请码。要在调用方的事务里调。"""
    conn.execute("INSERT INTO audit_log (at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
                 (now(at), actor, action, target, detail))
