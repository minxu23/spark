"""云端第 6 批：worker 入口、管理命令里的订阅和任务、处理进程的配置（docs/云端第1步方案.md 7、8.3 节）。

数据根目录都在 tmp_path。不联网（订阅源、模型换成假的），不碰 ~/.spark。
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from cloud import config
from cloud.__main__ import main
from cloud.processing import policy
from cloud.public import library
from cloud.public import subscriptions as public_subs
from cloud.worker import jobs, scheduler
from tests.test_cloud_processing import (ENV, FEED_URL, MODEL_KEY, ASR_KEY, _items, _rss, install_guards,  # noqa: F401
                                         net, note_files)

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _root(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    return root


def _args(**kw):
    return SimpleNamespace(**kw)


# ---------------------------------------------------------------- 配置

def test_处理进程的配置_优先级和默认值(tmp_path):
    root = _root(tmp_path)
    cfg = config.load(_args(data_root=str(root)), {})
    w = config.load_worker(cfg, None, {})
    assert (w.overall_model, w.asr_api_base, w.asr_model, w.max_items) == ("", "", "", 5)
    (root / "cloud.json").write_text(json.dumps({"max_items": 3, "asr_model": "w-file", "model": "m"}), "utf-8")
    cfg = config.load(_args(data_root=str(root)), {})
    w = config.load_worker(cfg, None, {"SPARK_CLOUD_ASR_MODEL": "w-env"})
    assert (w.max_items, w.asr_model) == (3, "w-env")
    w = config.load_worker(cfg, _args(max_items="7", asr_model=None), {"SPARK_CLOUD_MAX_ITEMS": "9"})
    assert (w.max_items, w.sources["max_items"]) == (7, "cli")


@pytest.mark.parametrize("bad", ["0", "101", "abc", "-1"])
def test_每次最多处理的条数写错(tmp_path, bad):
    cfg = config.load(_args(data_root=str(_root(tmp_path))), {})
    with pytest.raises(config.ConfigError, match="最多处理"):
        config.load_worker(cfg, None, {"SPARK_CLOUD_MAX_ITEMS": bad})


def test_cloud_json里不许放钥匙(tmp_path):
    root = _root(tmp_path)
    (root / "cloud.json").write_text(json.dumps({"openrouter_api_key": "x"}), "utf-8")
    with pytest.raises(config.ConfigError, match="不认识的项"):
        config.load(_args(data_root=str(root)), {})


# ---------------------------------------------------------------- worker 入口

def test_worker_缺模型名或钥匙_返回2_什么请求都没发(tmp_path, capsys, net):
    root = _root(tmp_path)
    assert main(["worker", "--data-root", str(root), "--once"], env=dict(ENV)) == 2
    assert "缺模型名" in capsys.readouterr().err
    assert main(["worker", "--data-root", str(root), "--once", "--model", "m"], env={}) == 2
    err = capsys.readouterr().err
    assert policy.ENV_OPENROUTER_KEY in err and ".spark" not in err
    assert main(["worker", "--data-root", str(root), "--once", "--model", "m",
                 "--asr-api-base", "https://127.0.0.1/v1", "--asr-model", "w"], env=dict(ENV)) == 2
    assert "转写地址" in capsys.readouterr().err
    assert net.requests == []
    assert not (root / "db").exists()   # 配置不对时什么都没写


def test_worker_once_跑一轮(tmp_path, capsys, net, monkeypatch):
    root = _root(tmp_path)
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 3))
    lib = library.locate(str(root))
    library.ensure(lib)
    sub = public_subs.add(lib, url=FEED_URL, name="测试资讯", kind="track", source_type="rss")
    monkeypatch.setattr(signal, "signal", lambda *a: None)   # 不改测试进程自己的信号处理
    g = install_guards(monkeypatch)
    assert main(["worker", "--data-root", str(root), "--once", "--model", "m", "--max-items", "2"], env=dict(ENV)) == 0
    assert g.hits == [] and g.spawned == []
    assert len(note_files(sub["folder"])) == 2
    err = capsys.readouterr().err
    assert "成功 2" in err and MODEL_KEY not in err


def test_worker_收到SIGTERM_退出返回0(tmp_path):
    root = _root(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    env.update(ENV, SPARK_CLOUD_DATA=str(root), SPARK_CLOUD_MODEL="m", SPARK_CLOUD_CHECK_INTERVAL="3600")
    proc = subprocess.Popen([sys.executable, str(ROOT / "bin" / "spark-cloud"), "worker"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 30
        db_file = root / "db" / "spark.sqlite3"
        while time.time() < deadline and not db_file.exists():   # 第一轮跑完（没有订阅）就在等下一轮
            time.sleep(0.05)
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    assert "收到信号" in err and "已退出" in err
    assert MODEL_KEY not in err + out


# ---------------------------------------------------------------- admin subscription

def test_admin_订阅_加_列_删(tmp_path, capsys, net):
    root = _root(tmp_path)
    base = ["admin", "--data-root", str(root)]
    assert main(base + ["subscription", "add", FEED_URL, "--kind", "info", "--name", "测试资讯",
                        "--source-type", "rss"], env={}) == 0
    out = capsys.readouterr().out
    assert "已加" in out and "Spark/信息/测试资讯" in out
    assert net.requests == []   # 名字、来源类型都给了：不探链接
    assert main(base + ["sub", "add", FEED_URL, "--kind", "track", "--name", "x", "--source-type", "rss"], env={}) == 1
    assert "已经订阅过了" in capsys.readouterr().err
    assert main(base + ["sub", "list"], env={}) == 0
    out = capsys.readouterr().out
    assert "测试资讯" in out and FEED_URL in out
    sub_id = public_subs.list_all(library.locate(str(root)))[0]["id"]
    assert main(base + ["sub", "remove", sub_id[:8]], env={}) == 0
    assert main(base + ["sub", "list"], env={}) == 0
    assert "没有公共订阅" in capsys.readouterr().out
    assert main(base + ["sub", "remove", sub_id], env={}) == 1


def test_admin_订阅_不给名字时探链接取名(tmp_path, capsys, net):
    root = _root(tmp_path)
    net.feeds["https://pod.example.com/rss"] = _rss("探到的播客", _items("单集", "pod.example.com", 2))
    assert main(["admin", "--data-root", str(root), "sub", "add", "https://pod.example.com/rss",
                 "--kind", "podcast"], env={}) == 0
    item = public_subs.list_all(library.locate(str(root)))[0]
    assert (item["name"], item["kind"], item["source_type"]) == ("探到的播客", "podcast", "rss")
    assert item["folder"].endswith(os.path.join("Spark", "播客", "探到的播客"))


@pytest.mark.parametrize("argv, msg", [
    (["sub", "add", "ftp://x.example.com/f", "--kind", "track", "--name", "a", "--source-type", "rss"], "http"),
    (["sub", "add", "https://u:p@x.example.com/f", "--kind", "track", "--name", "a", "--source-type", "rss"], "账号密码"),
    (["sub", "add", "https://x.example.com/f", "--kind", "video", "--name", "a", "--source-type", "rss"], "种类"),
])
def test_admin_订阅_参数不对(tmp_path, capsys, argv, msg):
    root = _root(tmp_path)
    assert main(["admin", "--data-root", str(root)] + argv, env={}) == 1
    assert msg in capsys.readouterr().err


def test_admin_订阅_立刻检查_只列新内容_不处理_不要钥匙(tmp_path, capsys, net, monkeypatch):
    """第 8b 批：钥匙只在 worker 进程里。sub check 只检查，不处理，没有模型名和钥匙也能跑。"""
    root = _root(tmp_path)
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 2))
    base = ["admin", "--data-root", str(root)]
    assert main(base + ["sub", "add", FEED_URL, "--kind", "track", "--name", "测试资讯", "--source-type", "rss"],
                env={}) == 0
    sub = public_subs.list_all(library.locate(str(root)))[0]
    capsys.readouterr()
    g = install_guards(monkeypatch)
    assert main(base + ["sub", "check", sub["id"]], env={}) == 0
    assert g.hits == [] and g.spawned == []
    out = capsys.readouterr().out
    assert "新内容 2 条" in out and "资讯条目" in out and "systemctl restart spark-worker" in out
    assert not [r for r in net.requests if r[0] != "get"]   # 只抓了列表，没调模型和转写
    assert note_files(sub["folder"]) == []   # 没处理
    assert main(base + ["job", "list"], env={}) == 0
    assert "没有任务记录" in capsys.readouterr().out
    # 处理用的选项不再收
    with pytest.raises(SystemExit):
        main(base + ["sub", "check", sub["id"], "--max-items", "2"], env={})
    capsys.readouterr()
    # worker 正拿着处理锁：不排队，直接说忙
    with scheduler.processing_lock(library.locate(str(root))):
        assert main(base + ["sub", "check", sub["id"]], env={}) == 1
    assert "已有处理在跑" in capsys.readouterr().err
    # 处理交给 worker：worker 跑一轮就处理掉，sub check 再看就没有新内容了
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    assert main(["worker", "--data-root", str(root), "--once", "--model", "m"], env=dict(ENV)) == 0
    assert len(note_files(sub["folder"])) == 2
    capsys.readouterr()
    assert main(base + ["sub", "check", sub["id"]], env={}) == 0
    out = capsys.readouterr().out
    assert "新内容 0 条" in out and "systemctl" not in out


def test_admin_任务列表_空的(tmp_path, capsys):
    root = _root(tmp_path)
    assert main(["admin", "--data-root", str(root), "job", "list"], env={}) == 0
    assert "没有任务记录" in capsys.readouterr().out


# ---------------------------------------------------------------- jobs 存取

def test_jobs_收尾只认在跑的_中断的统一改掉(tmp_path):
    from cloud import db
    root = _root(tmp_path)
    conn = db.open_db(str(root))
    try:
        a = jobs.start(conn, sub_id="s1", sub_name="一", kind="track", trigger="schedule")
        b = jobs.start(conn, sub_id="s2", sub_name="二", kind="podcast", trigger="admin")
        jobs.finish(conn, a, status="ok", counts={"found": 3, "processed": 2})
        with pytest.raises(LookupError):
            jobs.finish(conn, a, status="ok")
        with pytest.raises(ValueError):
            jobs.finish(conn, b, status="running")
        assert jobs.interrupt_stale(conn) == 1
        assert jobs.get(conn, b)["status"] == "interrupted"
        row = jobs.get(conn, a)
        assert (row["found"], row["processed"], row["status"]) == (3, 2, "ok")
    finally:
        conn.close()


def test_建命令行不导入处理相关的模块():
    """接口进程（spark-cloud api）也要建这份命令行：建的时候不带进 cloud.processing、cloud.worker、apps。"""
    code = ("import sys; from cloud.__main__ import build_parser; build_parser(); "
            "print(sorted(m for m in sys.modules if m.startswith(('cloud.processing', 'cloud.worker', 'apps'))))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, env=env,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "[]"



def test_公共库的两个位置_跟第5批的约定一致(tmp_path):
    root = str(_root(tmp_path))
    assert library.VAULT_REL == "public/vault" and library.SUBSCRIPTIONS_REL == "public/subscriptions.json"
    lib = library.locate(root)
    assert lib.vault_root == library.vault_root(root) == os.path.join(root, "public", "vault")
    assert lib.subscriptions_path == library.subscriptions_path(root) == os.path.join(root, "public", "subscriptions.json")
    assert lib.spark_dir == os.path.join(lib.vault_root, "Spark")


def test_常驻worker_处理锁被占时跳过这一轮_不退出(tmp_path):
    from tests.test_cloud_processing import make_worker
    root = _root(tmp_path)
    w = make_worker(root)
    logs, rounds = [], []
    w._log = logs.append
    lib = library.locate(str(root))
    library.ensure(lib)
    with scheduler.processing_lock(lib):
        def wait(secs):
            rounds.append(secs)
            return len(rounds) >= 2
        assert w.run_forever(sleep=wait) == 0
    assert len(rounds) == 2 and any("跳过" in m for m in logs)


def test_选条目_没试过的先做_上次失败的排后面():
    from cloud.processing import seam
    new = [{"id": "a", "last_error": "等补取：x"}, {"id": "b"}, {"id": "c", "last_error": "模型出错"}, {"id": "d"}]
    assert [e["id"] for e in seam._newest(new, 3)] == ["b", "d", "a"]
