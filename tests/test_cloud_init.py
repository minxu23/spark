"""云端第 7 批：spark-cloud admin init（docs/云端第1步方案.md 第 6 节、8.3 节、9.2 节第 16 步、第 10 节第 7 批）。

- 默认只预览：列出要建的目录、文件和权限，什么都不写；
- --apply 以后：目录、数据库、公共库骨架、布局标记、cloud.json 都在，权限对（不受 umask 影响）；
- 目标已有内容、是符号链接、不是目录、不归当前用户、上级不在：停下，不覆盖、不删除；
- 检查之后才冒出来的同名文件或符号链接（竞态）：停下，不写到数据根目录外面，不盖掉；
- 钥匙不进 cloud.json、不进输出；
- 建出来的公共库是分层的新布局；在上面跑第 6 批的流程，文件落在 播客/、信息/ 下。

数据根目录都在 tmp_path。不联网（订阅源、模型换成假的），不碰 ~/.spark。
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cloud import config, db
from cloud.__main__ import main
from cloud.admin import init
from cloud.db import migrate
from cloud.processing import policy
from cloud.public import library
from core import layout, output_layout
from core import manifest as core_manifest
from tests.test_cloud_processing import (FEED_URL, PODCAST_URL, _items, _rss, add_sub, install_guards,  # noqa: F401
                                         make_worker, net, note_files)

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOMAIN = "spark.example.com"
OR_KEY = "sk-or-should-never-appear-7f6e5d"
ASR_KEY = "asr-should-never-appear-4c3b2a"

EXPECTED = {   # 相对数据根目录 → (种类, 权限)
    ".": ("dir", 0o700),
    "cloud.json": ("file", 0o600),
    "db": ("dir", 0o700),
    "db/spark.sqlite3": ("file", 0o600),
    "db/backup": ("dir", 0o700),
    "public": ("dir", 0o700),
    "public/state": ("dir", 0o700),
    "public/state/locks": ("dir", 0o700),
    "public/tmp": ("dir", 0o700),
    "public/vault": ("dir", 0o755),
    "public/vault/Spark": ("dir", 0o755),
    "public/vault/Spark/播客": ("dir", 0o755),
    "public/vault/Spark/信息": ("dir", 0o755),
    "public/vault/Spark/会议": ("dir", 0o755),
    "public/vault/Spark/报告": ("dir", 0o755),
    "public/vault/Spark/报告/.layout": ("file", 0o644),
    "users": ("dir", 0o700),
    "tmp": ("dir", 0o700),
}


def run_init(root, *extra, env=None):
    """跑 main(["admin", "init", ...])，返回 (返回码, 标准输出, 标准错误)。"""
    out, err = io.StringIO(), io.StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    try:
        code = main(["admin", "init", "--data-root", str(root), *extra], env={} if env is None else env)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    return code, out.getvalue(), err.getvalue()


def tree(root) -> dict:
    """{相对路径: (种类, 权限, 大小, mtime_ns, 链接目标)}，不跟符号链接。用来证明什么都没变。"""
    root = str(root)
    if not os.path.lexists(root):
        return {}
    out = {}
    st = os.lstat(root)
    out["."] = ("dir", stat.S_IMODE(st.st_mode), 0, st.st_mtime_ns, None)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            st = os.lstat(p)
            kind = "link" if stat.S_ISLNK(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode) else "file"
            out[os.path.relpath(p, root)] = (kind, stat.S_IMODE(st.st_mode), st.st_size, st.st_mtime_ns,
                                             os.readlink(p) if kind == "link" else None)
    return out


def actual(root) -> dict:
    """{相对路径: (种类, 权限)}，去掉 SQLite 可能留下的 -wal、-shm。"""
    return {k: v[:2] for k, v in tree(root).items() if not k.endswith(("-wal", "-shm"))}


# ---------------------------------------------------------------- 预览

def test_预览_数据根目录不在_什么都不建(tmp_path):
    root = tmp_path / "data"
    code, out, err = run_init(root, "--domain", DOMAIN, "--model", "test/model-a")
    assert code == 0, err
    assert not os.path.lexists(root)
    assert sorted(os.listdir(tmp_path)) == []
    assert "预览" in out and "--apply" in out and "不在，会新建，0700" in out
    for rel, (kind, mode) in EXPECTED.items():
        if rel == ".":
            continue
        shown = rel + ("/" if kind == "dir" else "")
        assert f"{'目录' if kind == 'dir' else '文件'}  {mode:04o}  {shown}" in out, rel
    assert f'"domain": "{DOMAIN}"' in out


def test_预览_已有的空目录_不改权限不写东西(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    os.chmod(root, 0o755)
    before = tree(root)
    code, out, _ = run_init(root, "--domain", DOMAIN)
    assert code == 0
    assert tree(root) == before
    assert "已在，空的，权限 0755 → 0700" in out
    assert "提醒：没给模型名" in out


def test_预览_不改环境_不建家目录里的东西(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    code, _, _ = run_init(tmp_path / "data", "--domain", DOMAIN)
    assert code == 0
    assert not home.exists() and sorted(os.listdir(tmp_path)) == []


# ---------------------------------------------------------------- --apply

@pytest.mark.parametrize("umask", [0o022, 0o077, 0o000, 0o477])
def test_apply_全部建好_权限对_不受umask影响(tmp_path, umask):
    root = tmp_path / "data"
    old = os.umask(umask)
    try:
        code, out, err = run_init(root, "--domain", DOMAIN, "--model", "test/model-a", "--apply")
    finally:
        os.umask(old)
    assert code == 0, err
    assert actual(root) == EXPECTED
    assert "已建好" in out


def test_apply_已有的空目录收紧到0700(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    os.chmod(root, 0o755)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 0, err
    assert actual(root) == EXPECTED


def test_apply_数据库迁移到最新(tmp_path):
    root = tmp_path / "data"
    assert run_init(root, "--domain", DOMAIN, "--apply")[0] == 0
    conn = db.connect(db.db_path(str(root)))
    try:
        assert migrate.current_version(conn) == migrate.latest_version() >= 2
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"accounts", "jobs"} <= tables
    finally:
        conn.close()


def test_apply_公共库是分层的新布局_ensure什么都不用补(tmp_path):
    root = tmp_path / "data"
    assert run_init(root, "--domain", DOMAIN, "--apply")[0] == 0
    lib = library.locate(str(root))
    assert layout.is_layered(lib.spark_dir)
    assert output_layout.is_new_layout(lib.vault_root)
    with open(output_layout.marker_path(lib.vault_root), encoding="utf-8") as f:
        assert json.load(f) == output_layout.marker_content()
    assert library.ensure(lib) == []
    assert not os.path.exists(os.path.join(lib.vault_root, "output"))   # 没有旧的 output/


def test_apply_cloud_json_能被配置读回来(tmp_path):
    root = tmp_path / "data"
    code, _, err = run_init(root, "--domain", "Spark.Example.com", "--model", "test/model-a",
                            "--overall-model", "test/model-b", "--check-interval", "1800",
                            "--asr-api-base", "https://asr.example.com/v1/", "--asr-model", "whisper-1",
                            "--max-items", "3", "--port", "8781", "--apply")
    assert code == 0, err
    with open(root / "cloud.json", encoding="utf-8") as f:
        data = json.load(f)
    assert set(data) <= set(config.FILE_KEYS)
    assert data == {"domain": DOMAIN, "port": 8781, "model": "test/model-a", "overall_model": "test/model-b",
                    "check_interval": 1800, "asr_api_base": "https://asr.example.com/v1/",
                    "asr_model": "whisper-1", "max_items": 3}
    cfg = config.load(SimpleNamespace(data_root=str(root)), {}, need_domain=True)
    assert (cfg.domain, cfg.port, cfg.model, cfg.check_interval) == (DOMAIN, 8781, "test/model-a", 1800)
    assert {v for k, v in cfg.sources.items() if k != "data_root"} == {"file"}
    w = config.load_worker(cfg, None, {})
    assert (w.overall_model, w.asr_model, w.max_items) == ("test/model-b", "whisper-1", 3)
    # worker 用这份配置能组出合规的处理配置（钥匙另从环境变量来）
    p = policy.build(model=cfg.model, overall_model=w.overall_model, asr_api_base=w.asr_api_base,
                     asr_model=w.asr_model, env={policy.ENV_OPENROUTER_KEY: "k1", policy.ENV_ASR_KEY: "k2"})
    assert p.asr.api_base == "https://asr.example.com/v1"


def test_apply_默认值也写进cloud_json_空的不写(tmp_path):
    root = tmp_path / "data"
    assert run_init(root, "--domain", DOMAIN, "--apply")[0] == 0
    with open(root / "cloud.json", encoding="utf-8") as f:
        assert json.load(f) == {"domain": DOMAIN, "port": config.DEFAULT_PORT,
                                "check_interval": config.DEFAULT_CHECK_INTERVAL, "max_items": config.DEFAULT_MAX_ITEMS}


def test_钥匙不进cloud_json_也不进输出(tmp_path):
    root = tmp_path / "data"
    env = {policy.ENV_OPENROUTER_KEY: OR_KEY, policy.ENV_ASR_KEY: ASR_KEY, "SPARK_CLOUD_MODEL": "test/model-a"}
    code, out, err = run_init(root, "--domain", DOMAIN, "--asr-api-base", "https://asr.example.com/v1",
                              "--asr-model", "whisper-1", "--apply", env=env)
    assert code == 0, err
    for text in (out, err, (root / "cloud.json").read_text(encoding="utf-8")):
        assert OR_KEY not in text and ASR_KEY not in text
        assert "API_KEY" not in text
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            data = pathlib.Path(dirpath, name).read_bytes()
            assert OR_KEY.encode() not in data and ASR_KEY.encode() not in data


# ---------------------------------------------------------------- 已有内容就停下

@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("make", [
    lambda r: (r / "notes.md").write_text("别动我", encoding="utf-8"),
    lambda r: (r / ".hidden").write_text("x", encoding="utf-8"),
    lambda r: (r / "db").mkdir(),
    lambda r: (r / "cloud.json").write_text("{}", encoding="utf-8"),
    lambda r: (r / "lost+found").write_text("不是目录", encoding="utf-8"),
    lambda r: os.symlink("/", r / "lost+found"),
    lambda r: os.symlink("/nonexistent", r / "dangling"),
], ids=["文件", "点开头的文件", "空目录", "cloud.json", "lost+found是文件", "lost+found是链接", "断开的链接"])
def test_已有内容_停下_什么都不动(tmp_path, make, apply):
    root = tmp_path / "data"
    root.mkdir()
    make(root)
    before = tree(root)
    code, out, err = run_init(root, "--domain", DOMAIN, *(["--apply"] if apply else []))
    assert code == 1
    assert "已有内容" in err and "不覆盖、不删除" in err and "什么都没写" in err
    assert tree(root) == before
    assert out == ""


def test_只有lost_found目录_算空的(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    lf = root / "lost+found"
    lf.mkdir()
    (lf / "#123").write_text("fsck 找回的", encoding="utf-8")
    assert run_init(root, "--domain", DOMAIN)[0] == 0
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 0, err
    assert (lf / "#123").read_text(encoding="utf-8") == "fsck 找回的"
    got = actual(root)
    assert {k: v for k, v in got.items() if not k.startswith("lost+found")} == EXPECTED


def test_跑第二次_停下_不覆盖(tmp_path):
    root = tmp_path / "data"
    assert run_init(root, "--domain", DOMAIN, "--apply")[0] == 0
    (root / "cloud.json").write_text('{"domain": "other.example.com"}', encoding="utf-8")
    before = tree(root)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "已有内容" in err
    assert tree(root) == before


@pytest.mark.parametrize("apply", [False, True])
def test_数据根目录是符号链接_停下_链接指向的地方不动(tmp_path, apply):
    target = tmp_path / "elsewhere"
    target.mkdir()
    root = tmp_path / "data"
    os.symlink(target, root)
    code, _, err = run_init(root, "--domain", DOMAIN, *(["--apply"] if apply else []))
    assert code == 1 and "符号链接" in err
    assert os.listdir(target) == [] and os.path.islink(root)


@pytest.mark.parametrize("apply", [False, True])
def test_数据根目录是文件_停下(tmp_path, apply):
    root = tmp_path / "data"
    root.write_text("x", encoding="utf-8")
    code, out, err = run_init(root, "--domain", DOMAIN, *(["--apply"] if apply else []))
    # 读配置那一步就读不了 <根目录>/cloud.json（NotADirectoryError），返回 2；走不到 init
    assert code == 2 and "NotADirectoryError" in err and out == ""
    assert root.read_text(encoding="utf-8") == "x"
    with pytest.raises(init.Stop, match="不是目录"):
        init.inspect_root(str(root))


def test_上级目录不在_停下_不建上级(tmp_path):
    root = tmp_path / "a" / "b" / "data"
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "上级目录不存在" in err
    assert os.listdir(tmp_path) == []


def test_数据根目录不归当前用户_停下(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "不归当前用户" in err
    assert os.listdir(root) == []


# ---------------------------------------------------------------- 竞态：检查之后才冒出来的东西

def _skip_check(monkeypatch):
    """模拟「预览和检查时还是空的，真正动手时已经有东西了」：让只读检查放行。"""
    monkeypatch.setattr(init, "inspect_root", lambda root: init.RootState(exists=True, mode=0o700))


def test_竞态_动手时根目录里冒出东西_停下_什么都不写(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    os.chmod(root, 0o700)   # 动手时先收紧权限再查空；这里本来就是 0700，好证明别的都没动
    (root / "db").mkdir()
    _skip_check(monkeypatch)
    before = tree(root)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "已有内容" in err and "什么都没写" in err
    assert tree(root) == before


def test_竞态_建到一半冒出符号链接_不跟着写到外面(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _skip_check(monkeypatch)
    real_open = init._open_dir
    planted = []

    def open_and_plant(name, dir_fd):
        fd = real_open(name, dir_fd)
        if name == "public" and not planted:   # public/ 刚建好，有人在里面抢先放了指向外面的 vault 链接
            os.symlink(str(outside), os.path.join(root, "public", "vault"))
            planted.append(1)
        return fd

    monkeypatch.setattr(init, "_open_dir", open_and_plant)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "public/vault 已经在了" in err
    assert "没有回滚，也没有删除任何东西" in err
    assert os.listdir(outside) == []
    assert os.path.islink(root / "public" / "vault")
    assert not (root / "cloud.json").exists()


def test_竞态_目录被换成符号链接_打开时拒绝(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _skip_check(monkeypatch)
    real_mkdir = os.mkdir

    def mkdir_then_swap(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if path == "users":   # 刚建好 users/，有人把它换成指向外面的链接
            os.rmdir(os.path.join(root, "users"))
            os.symlink(str(outside), os.path.join(root, "users"))

    monkeypatch.setattr(init.os, "mkdir", mkdir_then_swap)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "打不开目录 users" in err
    assert os.listdir(outside) == []
    assert not (root / "cloud.json").exists()


def test_竞态_cloud_json被抢先放了_不覆盖(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _skip_check(monkeypatch)
    real_write = init._write_new

    def plant_then_write(name, data, mode, dir_fd):
        if name == "cloud.json":
            (root / "cloud.json").write_text("别人的", encoding="utf-8")
        return real_write(name, data, mode, dir_fd)

    monkeypatch.setattr(init, "_write_new", plant_then_write)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "cloud.json 已经在了" in err
    assert (root / "cloud.json").read_text(encoding="utf-8") == "别人的"


def test_apply_之后umask照原样(tmp_path):
    old = os.umask(0o022)
    try:
        assert run_init(tmp_path / "data", "--domain", DOMAIN, "--apply")[0] == 0
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(old)


def test_竞态_数据库路径被换到别处_核对出来停下(tmp_path, monkeypatch):
    root = tmp_path / "data"
    real_open_db = init.db.open_db

    def open_elsewhere(data_root):
        # 模拟按路径打开时，那个位置上已经换成了另一个文件（不是 init 独占建的那个）
        path = root / "db" / "spark.sqlite3"
        path.unlink()
        path.write_bytes(b"")
        return real_open_db(data_root)

    monkeypatch.setattr(init.db, "open_db", open_elsewhere)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1 and "不是同一个" in err
    assert not (root / "cloud.json").exists()


def test_中途失败_列出已建的_不回滚不删除(tmp_path, monkeypatch):
    root = tmp_path / "data"

    def boom(data_root):
        raise RuntimeError("迁移失败")

    monkeypatch.setattr(init.db, "open_db", boom)
    code, _, err = run_init(root, "--domain", DOMAIN, "--apply")
    assert code == 1
    assert "已经建了" in err and "db/spark.sqlite3" in err
    assert (root / "db" / "spark.sqlite3").exists()
    assert not (root / "cloud.json").exists()


# ---------------------------------------------------------------- 配置错误

@pytest.mark.parametrize("argv, msg", [
    ([], "缺对外域名"),
    (["--domain", DOMAIN, "--asr-api-base", "http://asr.example.com/v1", "--asr-model", "w"], "https"),
    (["--domain", DOMAIN, "--asr-api-base", "https://127.0.0.1/v1", "--asr-model", "w"], "IP"),
    (["--domain", DOMAIN, "--asr-model", "w"], "没给转写地址"),
    (["--domain", DOMAIN, "--asr-api-base", "https://asr.example.com/v1"], "没给转写模型名"),
    (["--domain", DOMAIN, "--model", "bad model"], "模型名写法不对"),
    (["--domain", DOMAIN, "--max-items", "0"], "最多处理的条数"),
    (["--domain", "http://spark.example.com"], "要写域名"),
])
def test_配置不对_返回2_什么都不写(tmp_path, argv, msg):
    root = tmp_path / "data"
    code, out, err = run_init(root, *argv, "--apply")
    assert code == 2 and msg in err, err
    assert not root.exists() and out == ""


# ---------------------------------------------------------------- 在建好的库上跑第 6 批的流程

def test_在init建的库上跑处理流程_文件落在播客和信息下(tmp_path, net, monkeypatch):
    root = tmp_path / "data"
    assert run_init(root, "--domain", DOMAIN, "--model", "test/model-a", "--apply")[0] == 0
    before = actual(root)
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 2))
    net.feeds[PODCAST_URL] = _rss("测试播客", _items("播客单集", "pod.example.com", 2))
    track = add_sub(root, FEED_URL, "测试资讯", "track")
    podcast = add_sub(root, PODCAST_URL, "测试播客", "podcast")
    lib = library.locate(str(root))
    g = install_guards(monkeypatch)

    rows = make_worker(root).run_once()

    assert g.hits == [] and g.spawned == []
    assert sorted(r["status"] for r in rows) == ["ok", "ok"], rows
    assert track["folder"] == os.path.join(lib.spark_dir, layout.TRACK_DIRNAME, "测试资讯")
    assert podcast["folder"] == os.path.join(lib.spark_dir, layout.SERIES_DIR, "测试播客")
    assert len(note_files(track["folder"])) == 2
    ok = [r for r in core_manifest.load(podcast["folder"])["entries"].values() if r.get("ok")]
    assert len(ok) == 2
    for r in ok:
        assert os.path.isfile(os.path.join(podcast["folder"], r["relative_path"]))
    # 笔记只落在 播客/、信息/ 下面；init 建的骨架和权限没被动
    notes = [os.path.relpath(os.path.join(d, f), lib.spark_dir)
             for d, _, fs in os.walk(lib.spark_dir) for f in fs if f.endswith(".md")]
    assert notes and all(n.split(os.sep)[0] in (layout.SERIES_DIR, layout.TRACK_DIRNAME) for n in notes), notes
    after = actual(root)
    assert {k: v for k, v in after.items() if k in before} == before
    assert layout.is_layered(lib.spark_dir) and output_layout.is_new_layout(lib.vault_root)


# ---------------------------------------------------------------- 入口脚本

def _run(*argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    return subprocess.run([sys.executable, str(ROOT / "bin" / "spark-cloud"), *argv],
                          capture_output=True, text=True, env=env, timeout=60)


def test_入口脚本_init_help():
    r = _run("admin", "init", "--help")
    assert r.returncode == 0
    assert "--apply" in r.stdout and "预览" in r.stdout


def test_入口脚本_预览再apply(tmp_path):
    root = tmp_path / "data"
    r = _run("admin", "init", "--data-root", str(root), "--domain", DOMAIN)
    assert r.returncode == 0 and not root.exists()
    r = _run("admin", "init", "--data-root", str(root), "--domain", DOMAIN, "--apply")
    assert r.returncode == 0, r.stderr
    assert actual(root) == EXPECTED
