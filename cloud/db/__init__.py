"""Spark Server 的数据库：SQLite（WAL），库文件 <数据根目录>/db/spark.sqlite3（云端第 1 步方案第 3 节）。

open_db(data_root)：打开库并升到最新迁移，返回连接。SQL 只出现在 cloud/db/ 和各存取模块里。
"""

from __future__ import annotations

import sqlite3

from cloud.db import migrate as _migrate
from cloud.db.connection import connect, db_path, transaction

__all__ = ["open_db", "connect", "db_path", "transaction"]


def open_db(data_root: str) -> sqlite3.Connection:
    conn = connect(db_path(data_root))
    try:
        _migrate.migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn
