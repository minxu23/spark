"""spark-cloud admin 里账号相关的命令：invite、account、session（docs/云端第1步方案.md 8.3 节、第 10 节第 4 批）。

数据根目录全用 tmp_path。密码走 --password-stdin 或替换 getpass，不出现在命令行参数和输出里。
"""

import io
import logging
import os
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import passwords, service, sessions, store  # noqa: E402

PW = "correct horse battery"
PW2 = "another long passphrase"


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


def _admin(tmp_path, *argv, stdin=None, monkeypatch=None):
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return main(["admin", *argv, "--data-root", str(tmp_path)], env={})


def _open(tmp_path):
    return db.open_db(str(tmp_path))


def test_invite_create_邀请码只打印一次_不进日志_能用来注册(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    assert _admin(tmp_path, "invite", "create", "U@example.com") == 0
    out, err = capsys.readouterr()
    m = re.search(r"邀请码[^：]*：(\S+)", out)
    assert m
    code = m.group(1)
    assert out.count(code) == 1 and code not in err
    assert "u@example.com" in out
    assert not [r for r in caplog.records if code in r.getMessage()]
    conn = _open(tmp_path)
    try:
        service.register(conn, code, "u@example.com", PW)
    finally:
        conn.close()
    assert _admin(tmp_path, "invite", "list") == 0
    out, _ = capsys.readouterr()
    assert "used" in out and code not in out


def test_invite_list和revoke(tmp_path, capsys):
    assert _admin(tmp_path, "invite", "list") == 0
    assert "没有邀请码" in capsys.readouterr().out
    _admin(tmp_path, "invite", "create", "u@example.com", "--days", "3")
    capsys.readouterr()
    _admin(tmp_path, "invite", "list")
    line = capsys.readouterr().out.strip()
    iid = line.split()[0]
    assert "unused" in line
    assert _admin(tmp_path, "invite", "revoke", iid) == 0
    assert _admin(tmp_path, "invite", "revoke", iid) == 1
    _admin(tmp_path, "invite", "list")
    assert "revoked" in capsys.readouterr().out


def test_invite_create_天数和邮箱不对返回1(tmp_path, capsys):
    assert _admin(tmp_path, "invite", "create", "u@example.com", "--days", "99") == 1
    assert _admin(tmp_path, "invite", "create", "不是邮箱") == 1
    assert "邮箱" in capsys.readouterr().err


def test_account_add_从标准输入读密码_不打印(tmp_path, capsys, monkeypatch):
    assert _admin(tmp_path, "account", "add", "a@example.com", "--role", "admin", "--password-stdin",
                  stdin=PW + "\n", monkeypatch=monkeypatch) == 0
    out, err = capsys.readouterr()
    assert PW not in out and PW not in err
    conn = _open(tmp_path)
    try:
        row = store.get_row(conn, "a@example.com")        # 管理员不走 service.login（只用管理后台）
        assert row["role"] == "admin" and passwords.verify_password(PW, row["password_hash"])
    finally:
        conn.close()
    assert _admin(tmp_path, "account", "add", "A@example.com", "--password-stdin",
                  stdin=PW + "\n", monkeypatch=monkeypatch) == 1
    assert "已有账号" in capsys.readouterr().err


def test_account_add_终端里输两次_对不上就不建(tmp_path, capsys, monkeypatch):
    answers = iter([PW, PW2])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert _admin(tmp_path, "account", "add", "a@example.com") == 1
    assert "不一样" in capsys.readouterr().err
    answers = iter([PW, PW])
    assert _admin(tmp_path, "account", "add", "a@example.com") == 0
    capsys.readouterr()


def test_account_add_密码太短返回1(tmp_path, capsys, monkeypatch):
    assert _admin(tmp_path, "account", "add", "a@example.com", "--password-stdin",
                  stdin="short\n", monkeypatch=monkeypatch) == 1
    err = capsys.readouterr().err
    assert "至少" in err and "short" not in err


def test_account_disable_enable_reset_session_revoke(tmp_path, capsys, monkeypatch):
    _admin(tmp_path, "account", "add", "u@example.com", "--password-stdin", stdin=PW + "\n", monkeypatch=monkeypatch)
    conn = _open(tmp_path)
    try:
        _, t1 = service.login(conn, "u@example.com", PW)
        assert _admin(tmp_path, "account", "disable", "u@example.com") == 0
        assert sessions.validate(conn, t1.token) is None
        assert store.get(conn, "u@example.com")["status"] == "disabled"
        assert _admin(tmp_path, "account", "enable", "u@example.com") == 0
        assert store.get(conn, "u@example.com")["status"] == "active"

        _, t2 = service.login(conn, "u@example.com", PW)
        assert _admin(tmp_path, "account", "reset-password", "u@example.com", "--password-stdin",
                      stdin=PW2 + "\n", monkeypatch=monkeypatch) == 0
        assert sessions.validate(conn, t2.token) is None
        service.login(conn, "u@example.com", PW2)

        _, t3 = service.login(conn, "u@example.com", PW2)
        assert _admin(tmp_path, "session", "revoke", "u@example.com") == 0
        assert sessions.validate(conn, t3.token) is None
    finally:
        conn.close()
    out, err = capsys.readouterr()
    for secret in (PW, PW2, t1.token, t2.token, t3.token):
        assert secret not in out and secret not in err
    assert _admin(tmp_path, "account", "list") == 0
    assert "u@example.com" in capsys.readouterr().out


def test_没有这个账号返回1(tmp_path, capsys, monkeypatch):
    for argv in (["account", "disable", "x@example.com"], ["account", "enable", "x@example.com"],
                 ["session", "revoke", "x@example.com"]):
        assert _admin(tmp_path, *argv) == 1
        assert "没有这个账号" in capsys.readouterr().err
    assert _admin(tmp_path, "account", "reset-password", "x@example.com", "--password-stdin",
                  stdin=PW + "\n", monkeypatch=monkeypatch) == 1


def test_数据根目录不存在_不建目录_返回1(tmp_path, capsys):
    missing = tmp_path / "没有"
    assert main(["admin", "invite", "list", "--data-root", str(missing)], env={}) == 1
    assert not missing.exists()
    assert "数据根目录不存在" in capsys.readouterr().err


def test_不带动作是用法错误(tmp_path):
    for group in ("invite", "account", "session"):
        with pytest.raises(SystemExit) as e:
            _admin(tmp_path, group)
        assert e.value.code == 2


def test_入口脚本_admin_help列出账号命令():
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    r = subprocess.run([sys.executable, str(ROOT / "bin" / "spark-cloud"), "admin", "--help"],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0
    for name in ("invite", "account", "session"):
        assert name in r.stdout
    r = subprocess.run([sys.executable, str(ROOT / "bin" / "spark-cloud"), "admin", "account", "--help"],
                       capture_output=True, text=True, env=env, timeout=60)
    for name in ("add", "list", "disable", "enable", "reset-password"):
        assert name in r.stdout
