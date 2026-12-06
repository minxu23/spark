"""cloud/config.py 和 cloud/__main__.py：配置优先级、缺项返回 2（子命令都已实现，各自的测试在别的文件）。

优先级：命令行 > 环境变量 > <数据根目录>/cloud.json > 默认值（docs/云端第1步方案.md 第 2、6 节）。
数据根目录全用 tmp_path。不碰 ~/.spark，不联网。
"""

import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import config  # noqa: E402
from cloud.__main__ import main  # noqa: E402


def _args(**kw):
    base = dict(data_root=None, domain=None, port=None, model=None, check_interval=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _file(root, **data):
    (pathlib.Path(root) / "cloud.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------- 默认值和各来源

def test_只给数据根目录和域名_其余是默认值(tmp_path):
    c = config.load(_args(data_root=str(tmp_path), domain="spark.example.com"), {})
    assert c.data_root == str(tmp_path)
    assert c.domain == "spark.example.com"
    assert (c.port, c.model, c.check_interval) == (8780, "", 3600)
    assert c.sources == {"data_root": "cli", "domain": "cli", "port": "default", "model": "default",
                         "check_interval": "default"}


def test_文件里的值生效(tmp_path):
    _file(tmp_path, domain="File.Example.com.", port=9001, model="m-file", check_interval=120)
    c = config.load(_args(data_root=str(tmp_path)), {})
    assert (c.domain, c.port, c.model, c.check_interval) == ("file.example.com", 9001, "m-file", 120)
    assert set(c.sources.values()) == {"cli", "file"}


def test_环境变量盖过文件(tmp_path):
    _file(tmp_path, port=9001, model="m-file", check_interval=120)
    env = {"SPARK_CLOUD_DOMAIN": "env.example.com", "SPARK_CLOUD_PORT": "9002",
           "SPARK_CLOUD_MODEL": "m-env", "SPARK_CLOUD_CHECK_INTERVAL": "240"}
    c = config.load(_args(data_root=str(tmp_path)), env)
    assert (c.domain, c.port, c.model, c.check_interval) == ("env.example.com", 9002, "m-env", 240)
    assert c.sources["domain"] == "env"


def test_命令行盖过环境变量和文件(tmp_path):
    _file(tmp_path, domain="file.example.com", port=9001, model="m-file", check_interval=120)
    env = {"SPARK_CLOUD_DOMAIN": "env.example.com", "SPARK_CLOUD_PORT": "9002",
           "SPARK_CLOUD_MODEL": "m-env", "SPARK_CLOUD_CHECK_INTERVAL": "240"}
    a = _args(data_root=str(tmp_path), domain="cli.example.com", port="9003", model="m-cli", check_interval="360")
    c = config.load(a, env)
    assert (c.domain, c.port, c.model, c.check_interval) == ("cli.example.com", 9003, "m-cli", 360)
    assert {c.sources[k] for k in ("domain", "port", "model", "check_interval")} == {"cli"}


def test_站点设置的域名和cloud_json对不上_拒绝(tmp_path):
    _file(tmp_path, domain="file.example.com")
    with pytest.raises(config.ConfigError) as e:
        config.load(_args(data_root=str(tmp_path)), {"SPARK_CLOUD_DOMAIN": "env.example.com"})
    assert "对不上" in str(e.value) and "site.env" in str(e.value)


def test_cloud_json的域名是别名之一_不算对不上(tmp_path):
    _file(tmp_path, domain="old.example.com")
    c = config.load(_args(data_root=str(tmp_path)),
                    {"SPARK_CLOUD_DOMAIN": "new.example.com", "SPARK_CLOUD_DOMAIN_ALIASES": "old.example.com  x.example.com"})
    assert c.domain == "new.example.com" and c.aliases == ("old.example.com", "x.example.com")
    # cloud.json 的域名跟主域名一样，也行
    _file(tmp_path, domain="new.example.com")
    assert config.load(_args(data_root=str(tmp_path)), {"SPARK_CLOUD_DOMAIN": "new.example.com"}).aliases == ()


def test_没有站点设置时_cloud_json的域名照旧生效(tmp_path):
    _file(tmp_path, domain="file.example.com")
    c = config.load(_args(data_root=str(tmp_path)), {})
    assert c.domain == "file.example.com" and c.aliases == ()


def test_别名写错_拒绝(tmp_path):
    _file(tmp_path)
    with pytest.raises(config.ConfigError):
        config.load(_args(data_root=str(tmp_path)), {"SPARK_CLOUD_DOMAIN": "a.example.com",
                                                      "SPARK_CLOUD_DOMAIN_ALIASES": "ok.example.com bad_name"})


def test_每一项各自找来源(tmp_path):
    _file(tmp_path, domain="file.example.com", port=9001)
    c = config.load(_args(data_root=str(tmp_path), model="m-cli"), {"SPARK_CLOUD_PORT": "9002"})
    assert (c.domain, c.port, c.model, c.check_interval) == ("file.example.com", 9002, "m-cli", 3600)
    assert (c.sources["domain"], c.sources["port"], c.sources["model"], c.sources["check_interval"]) == \
        ("file", "env", "cli", "default")


def test_数据根目录_命令行盖过环境变量_文件跟着数据根目录走(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _file(a, domain="a.example.com")
    _file(b, domain="b.example.com")
    c = config.load(_args(data_root=str(a)), {"SPARK_CLOUD_DATA": str(b)})
    assert (c.data_root, c.domain, c.sources["data_root"]) == (str(a), "a.example.com", "cli")
    c = config.load(_args(), {"SPARK_CLOUD_DATA": str(b)})
    assert (c.data_root, c.domain, c.sources["data_root"]) == (str(b), "b.example.com", "env")


def test_空字符串当没给(tmp_path):
    _file(tmp_path, domain="file.example.com")
    c = config.load(_args(data_root=str(tmp_path), domain=""), {"SPARK_CLOUD_DOMAIN": ""})
    assert (c.domain, c.sources["domain"]) == ("file.example.com", "file")


def test_不读真实环境变量和home(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_CLOUD_DOMAIN", "leak.example.com")
    c = config.load(_args(data_root=str(tmp_path)), {})   # 传了空 env，就不看 os.environ
    assert c.domain == ""


# ---------------------------------------------------------------- 缺项和写错

def test_缺数据根目录(tmp_path):
    with pytest.raises(config.ConfigError, match="缺数据根目录.*--data-root.*SPARK_CLOUD_DATA"):
        config.load(_args(domain="spark.example.com"), {})


def test_缺域名_只有要域名的命令才报(tmp_path):
    config.load(_args(data_root=str(tmp_path)), {})
    with pytest.raises(config.ConfigError, match="缺对外域名.*--domain.*SPARK_CLOUD_DOMAIN.*cloud.json"):
        config.load(_args(data_root=str(tmp_path)), {}, need_domain=True)


@pytest.mark.parametrize("bad", ["https://a.example.com", "a.example.com:443", "a.example.com/x", "localhost",
                                 "127.0.0.1", "-a.example.com", "a..example.com", "a b.example.com"])
def test_域名写错(tmp_path, bad):
    with pytest.raises(config.ConfigError, match="域名"):
        config.load(_args(data_root=str(tmp_path), domain=bad), {})


@pytest.mark.parametrize("bad", ["abc", "0", "65536", "-1", "80.5"])
def test_端口写错(tmp_path, bad):
    with pytest.raises(config.ConfigError, match="端口"):
        config.load(_args(data_root=str(tmp_path), port=bad), {})


def test_检查间隔写错(tmp_path):
    with pytest.raises(config.ConfigError, match="检查间隔"):
        config.load(_args(data_root=str(tmp_path)), {"SPARK_CLOUD_CHECK_INTERVAL": "0"})


def test_文件写错_说明是哪个文件(tmp_path):
    (tmp_path / "cloud.json").write_text("{坏的", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="cloud.json"):
        config.load(_args(data_root=str(tmp_path)), {})
    _file(tmp_path, domain="a.example.com", api_key="不该出现的值")
    with pytest.raises(config.ConfigError, match="不认识的项 api_key") as e:
        config.load(_args(data_root=str(tmp_path)), {})
    assert "不该出现的值" not in str(e.value)   # 只说项名，不回显值


def test_错误信息说明来源(tmp_path):
    _file(tmp_path, port="abc")
    with pytest.raises(config.ConfigError, match="cloud.json 的 port"):
        config.load(_args(data_root=str(tmp_path)), {})
    with pytest.raises(config.ConfigError, match="环境变量 SPARK_CLOUD_PORT"):
        config.load(_args(data_root=str(tmp_path)), {"SPARK_CLOUD_PORT": "abc"})
    with pytest.raises(config.ConfigError, match="命令行 --port"):
        config.load(_args(data_root=str(tmp_path), port="abc"), {})


# ---------------------------------------------------------------- 命令

def test_命令_缺数据根目录返回2并说明(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SPARK_CLOUD_DATA", raising=False)
    for cmd in (["api"], ["worker"], ["admin", "init"]):
        assert main(cmd + ["--domain", "spark.example.com"], env={}) == 2
        assert "缺数据根目录" in capsys.readouterr().err


def test_命令_api缺域名返回2并说明(tmp_path, capsys):
    assert main(["api", "--data-root", str(tmp_path)], env={}) == 2
    assert "缺对外域名" in capsys.readouterr().err


def test_命令_worker和admin不要域名(tmp_path, capsys):
    # worker 第 6 批已实现：缺模型名、钥匙时返回 2，但不是因为缺域名（测试在 tests/test_cloud_worker_admin.py）
    main(["worker", "--data-root", str(tmp_path)], env={})
    assert "缺对外域名" not in capsys.readouterr().err


# admin invite / account / session 第 4 批已实现，测试在 tests/test_cloud_admin_accounts.py。
# api 第 5 批已实现，测试在 tests/test_cloud_api.py。
# admin init 第 7 批已实现（init 自己要域名，写进 cloud.json），测试在 tests/test_cloud_init.py。


def test_命令_cloud_json里有域名就够(tmp_path, monkeypatch):
    from cloud.api import server   # 第 5 批：api 已实现，换掉真正起服务的那一步
    got = []
    monkeypatch.setattr(server, "run", lambda cfg: got.append(cfg.domain) or 0)
    _file(tmp_path, domain="spark.example.com")
    assert main(["api", "--data-root", str(tmp_path)], env={}) == 0
    assert got == ["spark.example.com"]


def test_命令_不带子命令是用法错误(capsys):
    with pytest.raises(SystemExit) as e:
        main([], env={})
    assert e.value.code == 2


# ---------------------------------------------------------------- 入口脚本

def _run(*argv, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(ROOT / "bin" / "spark-cloud"), *argv],
                          capture_output=True, text=True, env=env, timeout=60)


def test_入口脚本_模式755():
    assert (ROOT / "bin" / "spark-cloud").stat().st_mode & 0o777 == 0o755


def test_入口脚本_help列出子命令():
    r = _run("--help")
    assert r.returncode == 0
    for name in ("api", "worker", "admin"):
        assert name in r.stdout
    r = _run("admin", "--help")
    assert r.returncode == 0
    for name in ("init", "invite", "account", "subscription", "job"):
        assert name in r.stdout


def test_入口脚本_缺数据根目录返回2():
    r = _run("api")
    assert r.returncode == 2
    assert "缺数据根目录" in r.stderr
