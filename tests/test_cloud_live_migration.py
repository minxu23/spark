"""线上版本对账（docs/云端规格/线上版本对账与升级方案.md 第三节）：线上库做到 0014（private_workbench_settings），
main 的迁移从 0015 起顺延。核对：0014 一字不改；线上形状的库能升到最新、数据原样、外键对得上、结构跟从零建库一致。
不联网，数据在 tmp_path。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3

from cloud.db import migrate

LIVE_0014 = "private_workbench_settings"
LIVE_0014_SHA256 = "bb7f9422a2ac678df9247a1cc37d20766d9580e570cda2d0cd5a397a1d72807e"


def _connect(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _upto(tmp_path, n):
    folder = tmp_path / f"upto_{n}"
    folder.mkdir()
    for number, path in migrate.available():
        if number <= n:
            shutil.copy(path, folder / os.path.basename(path))
    return folder


def _schema(conn):
    return sorted(tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))


def test_0014是线上的那一份_一字不改():
    path = dict(migrate.available())[14]
    assert os.path.basename(path) == f"0014_{LIVE_0014}.sql"
    with open(path, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == LIVE_0014_SHA256


def test_线上形状的库_升到最新_数据原样_结构跟从零建库一致(tmp_path):
    live = _connect(tmp_path / "live.db")
    assert migrate.migrate(live, str(_upto(tmp_path, 14))) == 14
    live.execute("INSERT INTO accounts (id, email, password_hash, status, role, created_at, password_changed_at)"
                 " VALUES ('u1', 'a@example.com', 'h', 'active', 'user', 1, 1)")
    live.execute("INSERT INTO private_workbench_settings (account_id, provider, credential, model)"
                 " VALUES ('u1', 'openrouter', x'0102', 'm')")
    live.commit()
    latest = migrate.latest_version()
    assert latest > 14 and migrate.migrate(live) == latest
    row = live.execute("SELECT provider, hex(credential), model FROM private_workbench_settings").fetchone()
    assert tuple(row) == ("openrouter", "0102", "m")
    assert live.execute("PRAGMA foreign_key_check").fetchall() == []
    assert live.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'subscription_suggestions'").fetchone()[0] == 1
    fresh = _connect(tmp_path / "fresh.db")
    assert migrate.migrate(fresh) == latest
    assert _schema(live) == _schema(fresh)
