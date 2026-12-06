"""spark-cloud admin mail set / mail check（cloud/admin/mail.py）。

数据根目录全用 tmp_path；mailer.conf 用 --mailer-conf 指到临时文件。不连 SMTP，不碰真的 /etc/spark。
"""

import json
import os
import pathlib
import stat
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402

EXAMPLE = ROOT / "cloud" / "deploy" / "mailer.conf.example"


def _root(tmp_path, content=None, mode=0o640):
    data = {"domain": "spark.example.test", "model": "vendor/model", "max_items": 5} if content is None else content
    p = tmp_path / "cloud.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    p.chmod(mode)
    db.open_db(str(tmp_path)).close()
    return p


def _admin(tmp_path, *argv):
    return main(["admin", "mail", *argv, "--data-root", str(tmp_path)], env={})


def _audit_rows(tmp_path):
    conn = db.open_db(str(tmp_path))
    try:
        return conn.execute("SELECT actor, action, detail FROM audit_log WHERE action = 'mail.set'").fetchall()
    finally:
        conn.close()


def test_set_写对了能读回_其他项不变_权限不变(tmp_path, capsys):
    p = _root(tmp_path)
    before = json.loads(p.read_text())
    assert _admin(tmp_path, "set", "--from-addr", "noreply@mail.example.test", "--from-name", "Spark Cloud",
                  "--enable") == 0
    after = json.loads(p.read_text())
    assert after["mail"] == {"enabled": True, "from_addr": "noreply@mail.example.test", "from_name": "Spark Cloud"}
    assert {k: v for k, v in after.items() if k != "mail"} == before
    assert stat.S_IMODE(p.stat().st_mode) == 0o640
    from cloud import config
    got = config.load_mail_file(str(tmp_path))
    assert got.enabled and got.from_addr == "noreply@mail.example.test"
    assert not (tmp_path / "cloud.json.new").exists()
    rows = _audit_rows(tmp_path)
    assert len(rows) == 1 and rows[0][0] == "admin-cli" and "noreply@mail.example.test" in rows[0][2]


def test_set_没给的项保持原值_disable只改开关(tmp_path):
    p = _root(tmp_path, {"domain": "spark.example.test",
                         "mail": {"enabled": True, "from_addr": "a@mail.example.test", "from_name": "Old"}})
    assert _admin(tmp_path, "set", "--disable") == 0
    assert json.loads(p.read_text())["mail"] == {"enabled": False, "from_addr": "a@mail.example.test",
                                                 "from_name": "Old"}
    assert _admin(tmp_path, "set", "--from-name", "New") == 0
    assert json.loads(p.read_text())["mail"]["from_name"] == "New"


@pytest.mark.parametrize("argv", [
    ["--from-addr", "不是邮箱", "--enable"],
    ["--enable"],                                   # 开了发信却没有 from_addr
    ["--from-addr", "a@mail.example.test", "--from-name", "bad\nname"],
    [],                                             # 什么都没给
])
def test_set_写错不改文件_不记审计(tmp_path, argv, capsys):
    p = _root(tmp_path)
    raw = p.read_bytes()
    mtime = p.stat().st_mtime_ns
    assert _admin(tmp_path, "set", *argv) == 1
    assert p.read_bytes() == raw and p.stat().st_mtime_ns == mtime
    assert not (tmp_path / "cloud.json.new").exists()
    assert _audit_rows(tmp_path) == []
    assert capsys.readouterr().err


@pytest.mark.parametrize("key", ["host", "port", "security", "username", "public_url", "password"])
def test_set_cloud_json_的_mail_里有_host_这类项_报错不写(tmp_path, key, capsys):
    p = _root(tmp_path, {"domain": "spark.example.test", "mail": {"enabled": False, key: "x"}})
    raw = p.read_bytes()
    assert _admin(tmp_path, "set", "--from-addr", "a@mail.example.test", "--enable") == 1
    assert p.read_bytes() == raw
    assert _audit_rows(tmp_path) == []
    assert key in capsys.readouterr().err


def test_set_没有cloud_json_停下(tmp_path, capsys):
    assert _admin(tmp_path, "set", "--disable") == 1
    assert not (tmp_path / "cloud.json").exists()
    assert "init" in capsys.readouterr().err


def test_set_写文件失败_不留审计_原文件不变(tmp_path, monkeypatch):
    p = _root(tmp_path)
    raw = p.read_bytes()
    import cloud.admin.mail as m

    def boom(src, dst):
        raise OSError("disk")
    monkeypatch.setattr(m.os, "replace", boom)
    assert _admin(tmp_path, "set", "--from-addr", "a@mail.example.test", "--enable") == 1
    assert p.read_bytes() == raw
    assert _audit_rows(tmp_path) == []
    assert not (tmp_path / "cloud.json.new").exists()


def _conf(tmp_path, body):
    c = tmp_path / "mailer.conf"
    c.write_text(body, encoding="utf-8")
    return str(c)


def test_check_没开发信_直接通过(tmp_path, capsys):
    _root(tmp_path)
    assert _admin(tmp_path, "check", "--mailer-conf", str(tmp_path / "none")) == 0
    assert "没开" in capsys.readouterr().out


def test_check_开了发信_没有mailer_conf_不通过(tmp_path, capsys):
    _root(tmp_path, {"domain": "spark.example.test",
                     "mail": {"enabled": True, "from_addr": "a@mail.example.test"}})
    assert _admin(tmp_path, "check", "--mailer-conf", str(tmp_path / "none")) == 1
    assert "SPARK_CLOUD_SMTP_HOST" in capsys.readouterr().err


def test_check_样例去掉注释_加上网址_就是_SendGrid_默认值(tmp_path, capsys):
    """向导在主机上用同样的办法从 mailer.conf.example 生成 mailer.conf：这里照 load_mail 核对生成的内容。"""
    import re
    from cloud import config
    lines = []
    for ln in EXAMPLE.read_text(encoding="utf-8").splitlines():
        ln = re.sub(rf"^#\s*({config.ENV_PUBLIC_URL}=).*", r"\1https://spark.example.test", ln)
        if ln.strip() and not ln.startswith("#"):
            lines.append(ln)
    conf = _conf(tmp_path, "\n".join(lines) + "\n")
    _root(tmp_path, {"domain": "spark.example.test",
                     "mail": {"enabled": True, "from_addr": "a@mail.example.test", "from_name": "Spark Cloud"}})
    assert _admin(tmp_path, "check", "--mailer-conf", conf) == 0
    got = config.load_mail(str(tmp_path), __import__("cloud.admin.mail", fromlist=["x"]).parse_mailer_conf(
        pathlib.Path(conf).read_text()))
    assert (got.host, got.port, got.security, got.username) == ("smtp.sendgrid.net", 587, "starttls", "apikey")
    assert got.public_url == "https://spark.example.test"
    out = capsys.readouterr().out
    assert "smtp.sendgrid.net:587" in out and "https://spark.example.test" in out


@pytest.mark.parametrize("body,needle", [
    ("SPARK_CLOUD_SMTP_HOST=smtp.sendgrid.net\nSPARK_CLOUD_SMTP_PORT=465\nSPARK_CLOUD_SMTP_SECURITY=starttls\n", "465"),
    ("SPARK_CLOUD_SMTP_HOST=smtp.sendgrid.net\nSPARK_CLOUD_PUBLIC_URL=http://x.example.test\n", "PUBLIC_URL"),
])
def test_check_配错不通过(tmp_path, body, needle, capsys):
    _root(tmp_path, {"domain": "spark.example.test",
                     "mail": {"enabled": True, "from_addr": "a@mail.example.test"}})
    assert _admin(tmp_path, "check", "--mailer-conf", _conf(tmp_path, body)) == 1
    assert needle in capsys.readouterr().err


def test_check_不读进程环境变量里的_SMTP_项(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SPARK_CLOUD_SMTP_HOST", "smtp.sendgrid.net")
    _root(tmp_path, {"domain": "spark.example.test",
                     "mail": {"enabled": True, "from_addr": "a@mail.example.test"}})
    assert _admin(tmp_path, "check", "--mailer-conf", str(tmp_path / "none")) == 1


# ---------------------------------------------------------------- 安全审查的几条（root、符号链接、提交失败、标准输入）

def _enabled_root(tmp_path):
    return _root(tmp_path, {"domain": "spark.example.test",
                            "mail": {"enabled": True, "from_addr": "a@mail.example.test"}})


def test_set_以root跑_直接拒绝_什么都不写(tmp_path, monkeypatch, capsys):
    p = _root(tmp_path)
    raw = p.read_bytes()
    import cloud.admin.mail as m
    monkeypatch.setattr(m.os, "geteuid", lambda: 0)
    assert _admin(tmp_path, "set", "--from-addr", "a@mail.example.test", "--enable") == 1
    err = capsys.readouterr().err
    assert "root" in err and "spark-admin" in err
    assert p.read_bytes() == raw and _audit_rows(tmp_path) == []


def test_set_cloud_json是符号链接_拒绝(tmp_path, capsys):
    """cloud.json 换成指向别处文件的符号链接：返回 1；目标文件内容、权限不变；cloud.json 仍是那个链接；没有审计。"""
    other = tmp_path / "elsewhere"
    other.mkdir()
    real = other / "real.json"
    real.write_text(json.dumps({"domain": "spark.example.test"}), encoding="utf-8")
    real.chmod(0o604)
    root = tmp_path / "root"
    root.mkdir()
    (root / "cloud.json").symlink_to(real)
    db.open_db(str(root)).close()
    raw, mode = real.read_bytes(), stat.S_IMODE(real.stat().st_mode)
    assert main(["admin", "mail", "set", "--enable", "--from-addr", "a@mail.example.test",
                 "--data-root", str(root)], env={}) == 1
    assert "是符号链接，不改它" in capsys.readouterr().err
    assert real.read_bytes() == raw and stat.S_IMODE(real.stat().st_mode) == mode
    assert (root / "cloud.json").is_symlink() and os.readlink(root / "cloud.json") == str(real)
    assert _audit_rows(root) == []
    assert not [x for x in os.listdir(root) if x.startswith(".cloud.json.")]


def test_set_固定名的cloud_json_new预先放成符号链接_不受影响(tmp_path):
    p = _root(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (tmp_path / "cloud.json.new").symlink_to(victim)
    assert _admin(tmp_path, "set", "--from-addr", "a@mail.example.test", "--enable") == 0
    assert victim.read_text() == "keep"                      # 没有顺着链接写
    assert (tmp_path / "cloud.json.new").is_symlink()          # 链接还在，没被动
    assert json.loads(p.read_text())["mail"]["enabled"] is True
    assert not [x for x in os.listdir(tmp_path) if x.startswith(".cloud.json.")]    # 随机临时文件没留下


def test_set_提交失败_文件还原_没有审计_不打traceback(tmp_path, monkeypatch, capsys):
    p = _root(tmp_path)
    raw = p.read_bytes()
    mode = stat.S_IMODE(p.stat().st_mode)
    import sqlite3
    real_open = db.open_db

    class Proxy:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *a):
            if sql == "COMMIT":
                raise sqlite3.OperationalError("disk I/O error")
            return self._c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(db, "open_db", lambda root: Proxy(real_open(root)))
    assert _admin(tmp_path, "set", "--from-addr", "a@mail.example.test", "--enable") == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err and "数据库出错" in captured.err
    assert p.read_bytes() == raw and stat.S_IMODE(p.stat().st_mode) == mode
    monkeypatch.undo()
    assert _audit_rows(tmp_path) == []
    assert not [x for x in os.listdir(tmp_path) if x.startswith(".cloud.json.")]


def test_set_顺序_审计在换名之前_提交在换名之后(tmp_path, monkeypatch):
    _root(tmp_path)
    import cloud.admin.mail as m
    events = []
    real_audit, real_replace = m.audit, m.os.replace
    monkeypatch.setattr(m, "audit", lambda *a, **k: (events.append("audit"), real_audit(*a, **k))[1])
    monkeypatch.setattr(m.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    assert _admin(tmp_path, "set", "--from-addr", "a@mail.example.test", "--enable") == 0
    assert events == ["audit", "replace"]
    assert len(_audit_rows(tmp_path)) == 1


def test_check_conf读不到_报错写明要用root读的命令(tmp_path, monkeypatch, capsys):
    _enabled_root(tmp_path)
    import builtins
    real_open = builtins.open

    def deny(path, *a, **k):
        if str(path).endswith("mailer.conf"):
            raise PermissionError(13, "denied")
        return real_open(path, *a, **k)
    monkeypatch.setattr(builtins, "open", deny)
    assert _admin(tmp_path, "check", "--mailer-conf", str(tmp_path / "mailer.conf")) == 1
    err = capsys.readouterr().err
    assert "sudo cat /etc/spark/mailer.conf | spark-admin mail check --mailer-conf -" in err
    assert "root" in err


def test_check_从标准输入读conf_能通过(tmp_path, monkeypatch, capsys):
    _enabled_root(tmp_path)
    import io
    conf = ("SPARK_CLOUD_SMTP_HOST=smtp.sendgrid.net\nSPARK_CLOUD_SMTP_PORT=587\n"
            "SPARK_CLOUD_SMTP_SECURITY=starttls\nSPARK_CLOUD_SMTP_USERNAME=apikey\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO(conf))
    assert _admin(tmp_path, "check", "--mailer-conf", "-") == 0
    out = capsys.readouterr().out
    assert "smtp.sendgrid.net:587" in out
    # 没写 PUBLIC_URL：默认用 https://<主域名>
    assert "https://spark.example.test" in out


def test_check_从标准输入读到坏的conf_不通过(tmp_path, monkeypatch, capsys):
    _enabled_root(tmp_path)
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO("SPARK_CLOUD_SMTP_PORT=2525\n"))
    assert _admin(tmp_path, "check", "--mailer-conf", "-") == 1
    assert capsys.readouterr().err


# ---------------------------------------------------------------- cloud.json 读不了、--domain

def test_check_cloud_json坏了_不通过_没有traceback_不带cfg(tmp_path, capsys):
    """直接调 run_check（cfg 没给）：cloud.json 不是 JSON 时按「不通过」报出，返回非 0。"""
    import argparse
    import io
    import cloud.admin.mail as m
    (tmp_path / "cloud.json").write_text("{not json", encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    rc = m.run_check(argparse.Namespace(mailer_conf=str(tmp_path / "none"), domain=None), str(tmp_path), out, err)
    assert rc == m.EXIT_FAIL
    assert "不通过" in err.getvalue() and "Traceback" not in err.getvalue() + out.getvalue()


def test_check_cloud_json坏了_经命令行_非0_没有traceback(tmp_path, capsys):
    (tmp_path / "cloud.json").write_text("{not json", encoding="utf-8")
    assert _admin(tmp_path, "check", "--mailer-conf", str(tmp_path / "none")) != 0
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err + captured.out and captured.err


_SMTP = "SPARK_CLOUD_SMTP_HOST=smtp.sendgrid.net\nSPARK_CLOUD_SMTP_PORT=587\nSPARK_CLOUD_SMTP_SECURITY=starttls\n"


def test_check_给了domain_网页地址用它_不写估计(tmp_path, capsys):
    _enabled_root(tmp_path)              # cloud.json 的 domain 是 spark.example.test
    assert _admin(tmp_path, "check", "--mailer-conf", _conf(tmp_path, _SMTP), "--domain", "site.example.test") == 0
    out = capsys.readouterr().out
    assert "https://site.example.test" in out and "https://spark.example.test" not in out
    assert "按 cloud.json 估计" not in out and "取自 --domain" in out


def test_check_没给domain_用cloud_json的_并写明是估计(tmp_path, capsys):
    _enabled_root(tmp_path)
    assert _admin(tmp_path, "check", "--mailer-conf", _conf(tmp_path, _SMTP)) == 0
    out = capsys.readouterr().out
    assert "https://spark.example.test" in out
    assert "按 cloud.json 估计，跟 site.env 可能不同" in out


def test_check_mailer_conf写了PUBLIC_URL_不加估计说明(tmp_path, capsys):
    _enabled_root(tmp_path)
    body = _SMTP + "SPARK_CLOUD_PUBLIC_URL=https://web.example.test\n"
    assert _admin(tmp_path, "check", "--mailer-conf", _conf(tmp_path, body)) == 0
    out = capsys.readouterr().out
    assert "https://web.example.test" in out and "估计" not in out
