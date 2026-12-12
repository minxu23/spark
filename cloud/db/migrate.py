"""按编号跑迁移（云端第 1 步方案第 3 节）。

- 迁移文件在 cloud/db/migrations/，名字是 <四位编号>_<说明>.sql，编号从 0001 起连续。
- schema_migrations 表记做到哪一号。迁移只往前加，不手改表，不回退。
- 每一号迁移一个 BEGIN IMMEDIATE 事务：先在锁里重查做到哪一号，再执行，再记号。
  两个进程同时跑迁移时，后来的那个等锁，拿到锁后发现已经做过，就跳过。
- 库里的版本比代码认得的新（换回了旧代码），报错，不往下跑。
- 要重建表的迁移（0007 起）第一行写 FK_OFF_MARKER：事务外先关外键（事务里改 PRAGMA foreign_keys 不起作用），
  照样一个 BEGIN IMMEDIATE 事务做完；提交前 PRAGMA foreign_key_check 不为空就回滚、报错；不管成败，最后把外键打开。

只用标准库。
"""

from __future__ import annotations

import os
import re
import sqlite3
import time

from cloud.db.connection import transaction

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
FK_OFF_MARKER = "-- spark:foreign_keys=off"


class MigrationError(RuntimeError):
    pass


class MigrationFailed(MigrationError, sqlite3.OperationalError):
    """某一号迁移的 SQL 执行不下去。同时是 sqlite3.OperationalError，老的捕获写法照样接得住。"""


def _hint(number: int, error: sqlite3.Error) -> str:
    return (f"迁移 {number:04d} 做不下去（{type(error).__name__}：{error}）。"
            "库里的迁移记录和这版代码对不上，要先升级迁移：先在库的副本上验证；"
            "本机环境用 cloud/dev/local-dev.sh reset 重建")


def available(folder: str = MIGRATIONS_DIR) -> list[tuple[int, str]]:
    """[(编号, 文件路径)]，按编号排好。编号不连续或重复，报错。"""
    found = []
    for name in os.listdir(folder):
        m = _NAME.match(name)
        if m:
            found.append((int(m.group(1)), os.path.join(folder, name)))
        elif name.endswith(".sql"):
            raise MigrationError(f"迁移文件名不合规：{name}")
    found.sort()
    numbers = [n for n, _ in found]
    if numbers != list(range(1, len(numbers) + 1)):
        raise MigrationError(f"迁移编号要从 1 起连续：{numbers}")
    return found


def latest_version(folder: str = MIGRATIONS_DIR) -> int:
    items = available(folder)
    return items[-1][0] if items else 0


def _statements(sql: str) -> list[str]:
    """把一个迁移文件切成一条条语句（sqlite3.complete_statement 判断一条是否完整）。"""
    out, buf = [], ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    rest = "\n".join(x for x in buf.splitlines() if not x.strip().startswith("--")).strip()
    if rest:
        raise MigrationError("迁移文件末尾有没写完的语句")
    return out


def _ensure_table(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     " version INTEGER PRIMARY KEY,"
                     " applied_at INTEGER NOT NULL"
                     ") STRICT")


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    if row is None:
        return 0
    return int(conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0])


def migrate(conn: sqlite3.Connection, folder: str = MIGRATIONS_DIR) -> int:
    """把库升到最新。返回升级后的版本号。重复跑不做事。"""
    items = available(folder)
    known = items[-1][0] if items else 0
    _ensure_table(conn)
    if current_version(conn) > known:
        raise MigrationError(f"库的版本 {current_version(conn)} 比代码认得的 {known} 新，换回新代码再跑")
    for number, path in items:
        if current_version(conn) >= number:      # 锁外先看一眼，省得每次都拿写锁
            continue
        with open(path, encoding="utf-8") as f:
            text = f.read()
        statements = _statements(text)
        fk_off = text.startswith(FK_OFF_MARKER + "\n")
        if fk_off:
            conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with transaction(conn):
                if current_version(conn) >= number:  # 锁里再看一次：别的进程可能刚做完
                    continue
                try:
                    for stmt in statements:
                        conn.execute(stmt)
                except sqlite3.OperationalError as e:
                    raise MigrationFailed(_hint(number, e)) from e
                if fk_off:
                    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if bad:
                        raise MigrationError(f"迁移 {number:04d} 做完外键对不上（{len(bad)} 处），已回滚")
                conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                             (number, int(time.time())))
        finally:
            if fk_off:
                conn.execute("PRAGMA foreign_keys = ON")
    return current_version(conn)
