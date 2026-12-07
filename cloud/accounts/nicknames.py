"""昵称（Spark Cloud v0.3；规则来自 docs/云端规格/v0.3-昵称和推荐.md 第 3 节）。

- 去掉首尾空白后 2–20 个字符（NFC 码位数）。中间连续的空白合成一个空格。
- 允许：Unicode 字母（L）、数字（N）、组合符号（M）、空格，以及 _ - . ·。别的一律不要：@、表情、控制字符、
  零宽字符、双向控制字符、别的标点和符号。不能全是数字。保留名不能用。
- 至少有一个字母或数字。组合符号不能打头，连续最多 2 个（挡乱码）。
- 看不见的字符（Default_Ignorable_Code_Point，如 U+3164 填充符、变体选择符）一律拒收（common.invisible_char）。
- 查重用 nickname_key = NFKC → casefold → 去掉全部空格。`张 三` 和 `张三`、`Ａｌｉｃｅ` 和 `alice` 算同名。
  唯一性由 accounts_nickname_key 这个部分唯一索引保证；先查一遍只是为了给出干净的错误。
- 设了不能清空（没有清空的函数）。改：每个账号滚动 24 小时最多 3 次（nickname_changes 表数次数）。
  新昵称按 nickname_key 跟现在的一样：直接成功，什么都不改（回现在存的写法），不算次数、不写审计。
  所以只想改大小写、空格的写法改不了；要改先换一个别的名字。改名后旧名字马上能被别人用。
- 每次改名写审计 account.nickname（旧名、新名）；管理员改写 account.nickname_by_admin，不受 3 次限制。
"""

from __future__ import annotations

import sqlite3
import unicodedata
from typing import Optional

from cloud.accounts.common import ADMIN_ACTOR, audit, invisible_char, now as _now
from cloud.db.connection import transaction

MIN_LENGTH = 2
MAX_LENGTH = 20
CHANGES_PER_WINDOW = 3
WINDOW_SECONDS = 24 * 3600
EXTRA_CHARS = frozenset("_-.·")
MAX_MARK_RUN = 2
RESERVED = ("管理员", "admin", "administrator", "spark", "sparkcloud", "系统", "system", "官方")
BAD_MESSAGE = "昵称要 2 到 20 个字，只能用文字、数字、空格和 _ - . ·"
TAKEN_MESSAGE = "这个昵称已经有人用了"
LIMITED_MESSAGE = "昵称改得太勤了，请稍后再试"


class NicknameError(ValueError):
    """昵称不合规。"""


class NicknameTaken(Exception):
    pass


class NicknameLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__(LIMITED_MESSAGE)
        self.retry_after = max(1, int(retry_after))


def key_of(nickname: str) -> str:
    """查重用的规整写法：NFKC → casefold → 去掉全部空格（含全角空格）。"""
    folded = unicodedata.normalize("NFKC", nickname).casefold()
    return "".join(c for c in folded if not c.isspace())


_RESERVED_KEYS = frozenset(key_of(x) for x in RESERVED)


def normalize(raw) -> tuple[str, str]:
    """返回 (显示写法, 查重键)。不合规抛 NicknameError。"""
    if not isinstance(raw, str):
        raise NicknameError(BAD_MESSAGE)
    text = unicodedata.normalize("NFC", raw)
    for c in text:
        if invisible_char(c):                           # 控制、零宽、双向、换行、填充符等看不见的字符
            raise NicknameError(BAD_MESSAGE)
    text = " ".join(text.split())                       # 首尾去空白，中间的空白合成一个空格
    if not MIN_LENGTH <= len(text) <= MAX_LENGTH:
        raise NicknameError(BAD_MESSAGE)
    for c in text:
        if c == " " or c in EXTRA_CHARS:
            continue
        if unicodedata.category(c)[0] not in ("L", "N", "M"):
            raise NicknameError(BAD_MESSAGE)
    if all(c == " " or unicodedata.category(c)[0] == "N" for c in text):
        raise NicknameError(BAD_MESSAGE)
    if not any(unicodedata.category(c)[0] in ("L", "N") for c in text):     # 只有符号、组合符号、标点：不行
        raise NicknameError(BAD_MESSAGE)
    run = 0
    for i, c in enumerate(text):                                           # 组合符号不能打头，连续最多 2 个
        if unicodedata.category(c)[0] == "M":
            run += 1
            if i == 0 or run > MAX_MARK_RUN:
                raise NicknameError(BAD_MESSAGE)
        else:
            run = 0
    key = key_of(text)
    if key in _RESERVED_KEYS or len(key) < 1:
        raise NicknameError(BAD_MESSAGE)
    return text, key


def is_taken(conn: sqlite3.Connection, key: str, except_account: Optional[str] = None) -> bool:
    row = conn.execute("SELECT id FROM accounts WHERE nickname_key = ?", (key,)).fetchone()
    return row is not None and row["id"] != except_account


def get(conn: sqlite3.Connection, account_id: str) -> Optional[str]:
    row = conn.execute("SELECT nickname FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return row["nickname"] if row is not None else None


def assign(conn: sqlite3.Connection, account_id: str, nickname: str, key: str) -> None:
    """写昵称。要在调用方的写事务里调。键被别人占了抛 NicknameTaken（唯一索引是最后一道防线）。"""
    if not conn.in_transaction:
        raise RuntimeError("assign() 要在写事务里调")
    try:
        conn.execute("UPDATE accounts SET nickname = ?, nickname_key = ? WHERE id = ?", (nickname, key, account_id))
    except sqlite3.IntegrityError:
        raise NicknameTaken() from None


def check_available(conn: sqlite3.Connection, raw) -> tuple[str, str]:
    """注册前先查：合规、没人用。不合规抛 NicknameError，重名抛 NicknameTaken。"""
    text, key = normalize(raw)
    if is_taken(conn, key):
        raise NicknameTaken()
    return text, key


def change(conn: sqlite3.Connection, account_id: str, raw, now: Optional[int] = None) -> str:
    """本人改昵称。返回新昵称。不合规 NicknameError，重名 NicknameTaken，太勤 NicknameLimited。"""
    text, key = normalize(raw)
    t = _now(now)
    with transaction(conn):
        row = conn.execute("SELECT nickname, nickname_key FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise NicknameError(BAD_MESSAGE)
        if row["nickname_key"] == key:                  # 按规整写法跟现在的一样：什么都不改，回现在存的写法，不算次数
            return row["nickname"]
        if is_taken(conn, key, account_id):
            raise NicknameTaken()
        recent = [int(r["at"]) for r in conn.execute(
            "SELECT at FROM nickname_changes WHERE account_id = ? AND at > ? ORDER BY at",
            (account_id, t - WINDOW_SECONDS))]
        if len(recent) >= CHANGES_PER_WINDOW:
            raise NicknameLimited(recent[-CHANGES_PER_WINDOW] + WINDOW_SECONDS - t)
        assign(conn, account_id, text, key)
        conn.execute("INSERT INTO nickname_changes (account_id, at, old_nickname, new_nickname) VALUES (?, ?, ?, ?)",
                     (account_id, t, row["nickname"], text))
        audit(conn, account_id, "account.nickname", account_id, f"from={row['nickname'] or ''} to={text}", at=t)
        return text


def set_by_admin(conn: sqlite3.Connection, account_id: str, raw, actor: str = ADMIN_ACTOR,
                 now: Optional[int] = None) -> str:
    """管理员改昵称（处理冒名、不当昵称）。规则同上，不受 3 次限制，也不记进 nickname_changes。"""
    text, key = normalize(raw)
    t = _now(now)
    with transaction(conn):
        row = conn.execute("SELECT nickname FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise NicknameError(BAD_MESSAGE)
        if is_taken(conn, key, account_id):
            raise NicknameTaken()
        assign(conn, account_id, text, key)
        audit(conn, actor, "account.nickname_by_admin", account_id, f"from={row['nickname'] or ''} to={text}", at=t)
        return text
