"""站点设置里的域名（site.env：主域名、旧域名、部署名）在 Python 一侧的行为。

- 接口进程的 Host 检查同时认主域名和旧域名。
- 验证码邮件里的网页地址默认是 https://<主域名>；mailer.conf 的 SPARK_CLOUD_PUBLIC_URL 是覆盖项。
- admin site sync-domain：只改 cloud.json 的 domain，其余原样；以 root 跑或 cloud.json 是符号链接就拒绝。
不连网，不碰真的 /etc/spark。
"""

import json
import os
import pathlib
import stat
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import config, db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.api.app import create_app  # noqa: E402
from cloud.api import guard  # noqa: E402


def _root(tmp_path, data):
    p = tmp_path / "cloud.json"
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    p.chmod(0o640)
    db.open_db(str(tmp_path)).close()
    return p


def test_host_ok_认主域名和别名():
    assert guard.host_ok("new.example.com", "new.example.com", ("old.example.com",))
    assert guard.host_ok("OLD.example.com.", "new.example.com", ("old.example.com",))
    assert not guard.host_ok("evil.example.com", "new.example.com", ("old.example.com",))
    assert not guard.host_ok("old.example.com:443", "new.example.com", ("old.example.com",))
    assert not guard.host_ok("old.example.com", "new.example.com")          # 不给别名就不认


def test_接口进程_别名也能访问_去掉别名就拒绝(tmp_path):
    _root(tmp_path, {})
    app = create_app(str(tmp_path), "new.example.com", aliases=("old.example.com",))
    c = app.test_client()
    for host, code in (("new.example.com", 200), ("old.example.com", 200), ("other.example.com", 400)):
        assert c.get("/api/v1/health", headers={"Host": host}).status_code == code, host
    app2 = create_app(str(tmp_path), "new.example.com")
    assert app2.test_client().get("/api/v1/health", headers={"Host": "old.example.com"}).status_code == 400


def test_验证码邮件的网页地址_默认是主域名_conf可覆盖(tmp_path):
    _root(tmp_path, {"domain": "spark.example.test",
                     "mail": {"enabled": True, "from_addr": "a@mail.example.test"}})
    env = {config.ENV_SMTP_HOST: "smtp.example.net"}
    assert config.load_mail(str(tmp_path), env, domain="new.example.test").public_url == "https://new.example.test"
    assert config.load_mail(str(tmp_path), env).public_url == ""                       # 没有域名也没覆盖：不写
    over = dict(env, **{config.ENV_PUBLIC_URL: "https://other.example.test"})
    assert config.load_mail(str(tmp_path), over, domain="new.example.test").public_url == "https://other.example.test"


def test_邮件正文带主域名的网页地址(tmp_path):
    from cloud.mailer import main as mailer_main
    mail = config.MailConfig(enabled=True, host="smtp.example.net", from_addr="a@mail.example.test",
                             public_url="https://new.example.test")
    assert "https://new.example.test/account/reset" in mailer_main.reset_page_line(mail)


def _sync(tmp_path, domain):
    return main(["admin", "site", "sync-domain", "--data-root", str(tmp_path), "--domain", domain], env={})


def test_sync_domain_只改domain_其余和权限不变(tmp_path, capsys):
    p = _root(tmp_path, {"domain": "old.example.test", "model": "vendor/m", "mail": {"enabled": False}})
    assert _sync(tmp_path, "new.example.test") == 0
    data = json.loads(p.read_text())
    assert data == {"domain": "new.example.test", "model": "vendor/m", "mail": {"enabled": False}}
    assert stat.S_IMODE(p.stat().st_mode) == 0o640
    assert _sync(tmp_path, "new.example.test") == 0           # 重复跑
    assert "已经是" in capsys.readouterr().out


def test_sync_domain_cloud_json没有domain_什么都不做(tmp_path):
    p = _root(tmp_path, {"model": "vendor/m"})
    raw = p.read_bytes()
    assert _sync(tmp_path, "new.example.test") == 0
    assert p.read_bytes() == raw


def test_sync_domain_拒绝root_符号链接_坏域名(tmp_path, monkeypatch, capsys):
    p = _root(tmp_path, {"domain": "old.example.test"})
    raw = p.read_bytes()
    assert _sync(tmp_path, "Bad_Domain") == 2      # 配置读不过就是用法错（2）
    import cloud.admin.site as site
    monkeypatch.setattr(site.os, "geteuid", lambda: 0)
    assert _sync(tmp_path, "new.example.test") == 1
    monkeypatch.undo()
    assert p.read_bytes() == raw
    other = tmp_path / "x"
    other.mkdir()
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    (other / "cloud.json").symlink_to(real)
    assert main(["admin", "site", "sync-domain", "--data-root", str(other), "--domain", "new.example.test"],
                env={}) == 1
    assert "符号链接" in capsys.readouterr().err


# ---------------------------------------------------------------- sync-domain：审计、提交失败还原、符号链接

def _sync_audit(tmp_path):
    conn = db.open_db(str(tmp_path))
    try:
        return conn.execute("SELECT actor, action, detail FROM audit_log WHERE action = 'site.sync_domain'").fetchall()
    finally:
        conn.close()


def test_sync_domain_记审计(tmp_path):
    _root(tmp_path, {"domain": "old.example.test"})
    assert _sync(tmp_path, "new.example.test") == 0
    rows = _sync_audit(tmp_path)
    assert len(rows) == 1 and rows[0][0] == "admin-cli"
    assert "old.example.test" in rows[0][2] and "new.example.test" in rows[0][2]
    assert _sync(tmp_path, "new.example.test") == 0           # 没变就不记
    assert len(_sync_audit(tmp_path)) == 1


def test_sync_domain_顺序_审计在换名之前(tmp_path, monkeypatch):
    _root(tmp_path, {"domain": "old.example.test"})
    import cloud.admin.site as site
    import cloud.admin.mail as m
    events = []
    real_audit, real_replace = site.audit, m.os.replace
    monkeypatch.setattr(site, "audit", lambda *a, **k: (events.append("audit"), real_audit(*a, **k))[1])
    monkeypatch.setattr(m.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    assert _sync(tmp_path, "new.example.test") == 0
    assert events == ["audit", "replace"]


def test_sync_domain_提交失败_文件不变_没有审计(tmp_path, monkeypatch, capsys):
    p = _root(tmp_path, {"domain": "old.example.test", "model": "vendor/m"})
    raw, mode = p.read_bytes(), stat.S_IMODE(p.stat().st_mode)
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
    assert _sync(tmp_path, "new.example.test") == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err and "数据库出错" in captured.err
    assert p.read_bytes() == raw and stat.S_IMODE(p.stat().st_mode) == mode
    monkeypatch.undo()
    assert _sync_audit(tmp_path) == []
    assert not [x for x in os.listdir(tmp_path) if x.startswith(".cloud.json.")]


def test_sync_domain_cloud_json是符号链接_目标内容权限不变_链接还在(tmp_path, capsys):
    other = tmp_path / "elsewhere"
    other.mkdir()
    real = other / "real.json"
    real.write_text(json.dumps({"domain": "old.example.test"}), encoding="utf-8")
    real.chmod(0o604)
    root = tmp_path / "root"
    root.mkdir()
    (root / "cloud.json").symlink_to(real)
    db.open_db(str(root)).close()
    raw, mode = real.read_bytes(), stat.S_IMODE(real.stat().st_mode)
    assert _sync(root, "new.example.test") == 1
    assert "是符号链接，不改它" in capsys.readouterr().err
    assert real.read_bytes() == raw and stat.S_IMODE(real.stat().st_mode) == mode
    assert (root / "cloud.json").is_symlink() and os.readlink(root / "cloud.json") == str(real)
    assert _sync_audit(root) == []
