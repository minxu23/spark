"""云端第 2 步第 2 批：私有库的位置和文件存取（docs/云端第2步方案.md 2.4 节、3.5 节、第 5 节、7.2 节第 2 批）。

核对：
- ensure() 建出的库是分层布局加报告新布局，目录 0700、文件 0600；已有内容不动。
- locate() 只认 32 位小写十六进制的账号 id。
- 写：带条件；条件不对不写；中途被杀不留半个文件；名字超 200 字节、只差大小写、只差 NFC/NFD 的被拒。
- 删：只移进回收区；内容没丢；重名的不互相覆盖。
- 两个进程同时写同一个文件：只有一个成功，另一个 412。
- 符号链接、..、绝对路径、点开头的文件夹，以及核对和打开之间换成符号链接：都到不了本人库以外。
- 缓存按账号分开。
- 「全局读取一调就抛错」的替身开着跑通。

数据根目录全在 tmp_path。不联网，不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import textwrap
import time
import unicodedata
from types import SimpleNamespace

import pytest

from cloud import config
from cloud.private import files, vaults
from core import layout, output_layout
from core.api_v1.errors import ApiError
from tests.test_cloud_processing import install_guards

ROOT = pathlib.Path(__file__).resolve().parent.parent
A = "a" * 32
B = "b" * 32
C = "0123456789abcdef" * 2
NOTE = "Spark/笔记/同名.md"


def sha_of(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@pytest.fixture
def data_root(tmp_path):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "users").mkdir(mode=0o700)
    return root


@pytest.fixture
def env(data_root):
    reg = files.CacheRegistry()
    out = {}
    for acc in (A, B, C):
        pv = vaults.locate(str(data_root), acc)
        vaults.ensure(pv)
        out[acc] = SimpleNamespace(pv=pv, cache=reg.get(acc))
    out["reg"] = reg
    return out


def snapshot(path: pathlib.Path) -> dict:
    """目录下每一项（不跟随链接）：相对路径 → (类型, 内容或链接目标)。"""
    out = {}
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, path)
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(full))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", None)
            else:
                out[rel] = ("file", pathlib.Path(full).read_bytes())
    return out


def write(e, rel, data: bytes, **kw):
    return files.write(e.pv, e.cache, rel, data, **kw)


def code_of(excinfo) -> tuple[int, str]:
    return excinfo.value.status, excinfo.value.code


# ---------------------------------------------------------------- 位置和骨架

@pytest.mark.parametrize("bad", ["A" * 32, "a" * 31, "a" * 33, "g" * 32, "../" + "a" * 29, "a" * 32 + "\n",
                                 "", None, 123, "a" * 16 + "/" + "a" * 15, " " + "a" * 31, "ａ" * 32])
def test_locate_账号id不是32位小写十六进制就抛错(data_root, bad):
    with pytest.raises(vaults.AccountIdError):
        vaults.locate(str(data_root), bad)
    with pytest.raises(vaults.AccountIdError):
        files.CacheRegistry().get(bad)


def test_locate_只算路径_不碰磁盘(data_root):
    pv = vaults.locate(str(data_root), A)
    assert pv.root == str(data_root / "users" / A)
    assert pv.vault_root == str(data_root / "users" / A / "vault")
    assert pv.spark_dir == str(data_root / "users" / A / "vault" / "Spark")
    assert not os.path.exists(pv.root)


def test_骨架_七个顶层目录_跟公共库的分开定义():
    from cloud.public import library
    assert set(vaults.PRIVATE_TOP_DIRS) == {"会议", "播客", "信息", "剪藏", "论文", "笔记", "报告"}
    assert vaults.PRIVATE_TOP_DIRS is not library.VAULT_TOP_DIRS
    assert len(library.VAULT_TOP_DIRS) == 4


def test_ensure_建出分层布局加新布局_目录0700_文件0600(data_root):
    pv = vaults.locate(str(data_root), A)
    made = vaults.ensure(pv)
    assert layout.is_layered(pv.spark_dir)
    assert output_layout.is_new_layout(pv.vault_root)
    for path, mode in vaults.skeleton(pv):
        st = os.lstat(path)
        assert stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700 == mode, path
    for f in (output_layout.marker_path(pv.vault_root), pv.lock_path):
        assert stat.S_IMODE(os.lstat(f).st_mode) == 0o600, f
    assert json.loads(pathlib.Path(output_layout.marker_path(pv.vault_root)).read_text("utf-8")) == \
        output_layout.marker_content()
    assert f"users/{A}/vault/Spark/报告/.layout" in made
    assert vaults.ensure(pv) == []
    assert not os.path.exists(os.path.join(pv.vault_root, "output"))


def test_ensure_已有内容一样不动(data_root):
    pv = vaults.locate(str(data_root), A)
    os.makedirs(os.path.join(pv.spark_dir, "笔记"), mode=0o755)
    os.chmod(os.path.join(pv.spark_dir, "笔记"), 0o755)
    note = pathlib.Path(pv.spark_dir) / "笔记" / "旧.md"
    note.write_text("旧内容", encoding="utf-8")
    os.makedirs(os.path.join(pv.spark_dir, "报告"))
    marker = pathlib.Path(output_layout.marker_path(pv.vault_root))
    marker.write_text("自己写的标记", encoding="utf-8")
    vaults.ensure(pv)
    assert note.read_text("utf-8") == "旧内容"
    assert marker.read_text("utf-8") == "自己写的标记"
    assert stat.S_IMODE(os.stat(os.path.join(pv.spark_dir, "笔记")).st_mode) == 0o755
    assert layout.is_layered(pv.spark_dir) and output_layout.is_new_layout(pv.vault_root)


def test_ensure_users不在就停_不建(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    pv = vaults.locate(str(root), A)
    with pytest.raises(vaults.Unavailable):
        vaults.ensure(pv)
    assert os.listdir(root) == []


def test_ensure_账号目录或某一级是符号链接_不跟过去(data_root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, data_root / "users" / A)
    with pytest.raises(vaults.Unavailable):
        vaults.ensure(vaults.locate(str(data_root), A))
    assert os.listdir(outside) == []
    pv = vaults.locate(str(data_root), B)
    os.makedirs(pv.root)
    os.symlink(outside, pv.vault_root)
    with pytest.raises(vaults.Unavailable):
        vaults.ensure(pv)
    assert os.listdir(outside) == []


# ---------------------------------------------------------------- 写：条件

def test_写_新建_读回_清单(env):
    e = env[A]
    r = write(e, "Spark/笔记/子/a.md", "你好".encode(), if_none_match=True)
    assert r["created"] is True and r["sha"] == sha_of("你好".encode()) and r["size"] == 6
    data, sha = files.read(e.pv, e.cache, "Spark/笔记/子/a.md")
    assert data == "你好".encode() and sha == r["sha"]
    listing = files.list_files(e.pv, e.cache)
    assert listing["version"] == 1
    assert [(x["path"], x["sha"], x["size"]) for x in listing["files"]] == [("Spark/笔记/子/a.md", r["sha"], 6)]
    assert isinstance(listing["files"][0]["mtime_ms"], int)
    full = pathlib.Path(e.pv.vault_root) / "Spark/笔记/子/a.md"
    assert stat.S_IMODE(full.stat().st_mode) == 0o600
    assert stat.S_IMODE(full.parent.stat().st_mode) == 0o700
    assert os.listdir(e.pv.tmp_dir) == []


def test_写_不带条件428_两个都带400_sha写法不对400(env):
    e = env[A]
    with pytest.raises(ApiError) as ex:
        write(e, NOTE, b"x")
    assert code_of(ex) == (428, "precondition_required")
    with pytest.raises(ApiError) as ex:
        write(e, NOTE, b"x", if_none_match=True, if_match="0" * 40)
    assert code_of(ex) == (400, "bad_precondition")
    for bad in ("0" * 39, "G" * 40, "A" * 40, '"' + "0" * 40 + '"', ""):
        with pytest.raises(ApiError) as ex:
            write(e, NOTE, b"x", if_match=bad)
        assert code_of(ex) == (400, "bad_precondition")
    assert not os.path.exists(os.path.join(e.pv.vault_root, NOTE))


def test_写_条件不对不写_412带当前sha(env):
    e = env[A]
    first = write(e, NOTE, b"v1", if_none_match=True)
    with pytest.raises(files.PreconditionFailed) as ex:
        write(e, NOTE, b"v2", if_none_match=True)
    assert ex.value.status == 412 and ex.value.current_sha == first["sha"]
    with pytest.raises(files.PreconditionFailed) as ex:
        write(e, NOTE, b"v2", if_match="0" * 40)
    assert ex.value.current_sha == first["sha"]
    assert files.read(e.pv, e.cache, NOTE)[0] == b"v1"
    with pytest.raises(files.PreconditionFailed) as ex:
        write(e, "Spark/笔记/不在.md", b"v", if_match=first["sha"])
    assert ex.value.current_sha is None
    assert not os.path.exists(os.path.join(e.pv.vault_root, "Spark/笔记/不在.md"))
    second = write(e, NOTE, b"v2", if_match=first["sha"])
    assert second["created"] is False and files.read(e.pv, e.cache, NOTE)[0] == b"v2"


def test_写_重发_412里的sha等于自己这份(env):
    e = env[A]
    r = write(e, NOTE, b"same", if_none_match=True)
    with pytest.raises(files.PreconditionFailed) as ex:
        write(e, NOTE, b"same", if_none_match=True)
    assert ex.value.current_sha == r["sha"] == sha_of(b"same")


def test_写_正文要UTF8_单个文件上限_总量上限(env):
    e = env[A]
    with pytest.raises(ApiError) as ex:
        write(e, NOTE, b"\xff\xfe", if_none_match=True)
    assert code_of(ex) == (400, "not_utf8")
    small = files.Limits(quota_bytes=10 * files.MB, file_max_bytes=100)   # 第 4 批起用量按占盘算，骨架本身就占几个 BLOCK
    with pytest.raises(ApiError) as ex:
        write(e, NOTE, b"x" * 101, if_none_match=True, limits=small)
    assert code_of(ex) == (413, "too_large")
    write(e, NOTE, b"x" * 100, if_none_match=True, limits=small)
    before = snapshot(pathlib.Path(e.pv.root))
    tight = files.Limits(quota_bytes=files.usage(e.pv, e.cache, fresh=True).total + 50, file_max_bytes=100)
    with pytest.raises(ApiError) as ex:
        write(e, "Spark/笔记/新.md", b"y" * 51, if_none_match=True, limits=tight)
    assert code_of(ex) == (413, "quota_exceeded")
    assert snapshot(pathlib.Path(e.pv.root)) == before
    # 覆盖时按差值算：同样大小的覆盖不超
    write(e, NOTE, b"z" * 100, if_match=sha_of(b"x" * 100), limits=tight)


def test_用量_回收区和临时区也算(env):
    e = env[A]
    r = write(e, NOTE, b"x" * 1000, if_none_match=True)
    u1 = files.usage(e.pv, e.cache, fresh=True)
    files.delete(e.pv, e.cache, NOTE, if_match=r["sha"])
    u2 = files.usage(e.pv, e.cache, fresh=True)
    assert u2.vault_bytes == u1.vault_bytes - files.disk_bytes(1000)     # 第 4 批起按占盘算
    assert u2.trash_bytes >= files.disk_bytes(1000) and u2.total >= u1.total
    assert files.usage(e.pv, e.cache).total == u2.total   # 缓存


def test_用量缓存_写和删时跟着调(env):
    e = env[A]
    files.usage(e.pv, e.cache, fresh=True)
    r = write(e, NOTE, b"x" * 300, if_none_match=True)
    cached = files.usage(e.pv, e.cache)
    assert cached == files.usage(e.pv, e.cache, fresh=True)
    files.delete(e.pv, e.cache, NOTE, if_match=r["sha"])
    assert files.usage(e.pv, e.cache) == files.usage(e.pv, e.cache, fresh=True)


# ---------------------------------------------------------------- 写：名字规则

@pytest.mark.parametrize("rel, code", [
    ("../" + B + "/vault/Spark/笔记/同名.md", "bad_path"),
    ("Spark/笔记/../../../" + B + "/vault/Spark/笔记/同名.md", "bad_path"),
    ("/etc/passwd.md", "bad_path"),
    ("Spark\\笔记\\a.md", "bad_path"),
    ("Spark/笔记/a\x00.md", "bad_path"),
    ("Spark/笔记/.hidden/a.md", "bad_path"),
    ("Spark/.obsidian/a.md", "bad_path"),
    ("Spark/笔记/.a.md", "bad_path"),
    ("Spark/笔记//a.md", "bad_path"),
    ("~/a.md", "bad_path"),
    ("C:/a.md", "bad_path"),
    ("Spark/a.md", "bad_path"),
    ("Spark/别的/a.md", "bad_path"),
    ("a.md", "bad_path"),
    ("notes/笔记/a.md", "bad_path"),
    ("Spark/笔记/a.txt", "bad_type"),              # v0.4 第 2 批：不在白名单里一律 bad_type
    ("Spark/笔记/a.svg", "bad_type"),
    ("Spark/笔记/a", "bad_type"),
    ("Spark/笔记/a.md.tmp", "bad_type"),
    ("Spark/笔记", "bad_path"),
    ("Spark/笔记/a\udcff.md", "bad_path"),
    ("users/" + B + "/vault/Spark/笔记/同名.md", "bad_path"),
])
def test_写和删_路径不合规都拒_什么都不变(env, data_root, rel, code):
    e = env[A]
    before = snapshot(data_root)
    with pytest.raises(ApiError) as ex:
        write(e, rel, b"evil", if_none_match=True)
    assert code_of(ex) == (400, code)
    with pytest.raises(ApiError) as ex:
        files.delete(e.pv, e.cache, rel, if_match="0" * 40)
    assert ex.value.status == 400
    assert snapshot(data_root) == before


def test_写_名字超200字节被拒_正好200字节可以(env):
    e = env[A]
    ok = "字" * 66 + "x.md"          # 66*3 + 1 + 3 = 202 → 超
    assert len(ok.encode()) == 202
    with pytest.raises(ApiError) as ex:
        write(e, f"Spark/笔记/{ok}", b"x", if_none_match=True)
    assert code_of(ex) == (400, "name_too_long")
    fit = "字" * 65 + "ab.md"        # 195 + 5 = 200
    assert len(fit.encode()) == 200
    write(e, f"Spark/笔记/{fit}", b"x", if_none_match=True)
    folder = "夹" * 67                # 201 字节的文件夹名
    with pytest.raises(ApiError) as ex:
        write(e, f"Spark/笔记/{folder}/a.md", b"x", if_none_match=True)
    assert code_of(ex) == (400, "name_too_long")


def test_写_只差大小写或只差NFC_NFD的被拒(env):
    e = env[A]
    write(e, "Spark/笔记/Note.md", b"x", if_none_match=True)
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    assert nfc != nfd
    write(e, f"Spark/笔记/{nfc}", b"x", if_none_match=True)
    before = snapshot(pathlib.Path(e.pv.vault_root))
    for name in ("note.md", "NOTE.md", nfd, unicodedata.normalize("NFD", "CAFÉ.md")):
        with pytest.raises(ApiError) as ex:
            write(e, f"Spark/笔记/{name}", b"y", if_none_match=True)
        # macOS 的 APFS 本身就不分 NFC/NFD：那里可能直接撞到已有文件，得到 412；ext4 上是 409
        assert ex.value.status in (409, 412), name
        if ex.value.status == 409:
            assert ex.value.code == "name_conflict"
    write(e, "Spark/笔记/Folder/a.md", b"x", if_none_match=True)
    with pytest.raises(ApiError) as ex:
        write(e, "Spark/笔记/folder/b.md", b"x", if_none_match=True)
    assert code_of(ex) == (409, "name_conflict")
    after = snapshot(pathlib.Path(e.pv.vault_root))
    assert {k: v for k, v in after.items() if "Folder" not in k} == before
    # 同名覆盖不算撞名
    write(e, "Spark/笔记/Note.md", b"z", if_match=sha_of(b"x"))


def test_撞名键():
    assert files.name_key("Note.md") == files.name_key("NOTE.MD")
    assert files.name_key(unicodedata.normalize("NFC", "é")) == files.name_key(unicodedata.normalize("NFD", "É"))
    assert files.name_key("a.md") != files.name_key("b.md")


# ---------------------------------------------------------------- 写：中途失败、被杀

def test_写_rename之前出错_目标不变_临时文件去掉(env, monkeypatch):
    e = env[A]
    write(e, NOTE, b"old", if_none_match=True)

    def boom(*a, **k):
        raise OSError(5, "模拟出错")
    monkeypatch.setattr(files.os, "rename", boom)
    with pytest.raises(OSError):
        write(e, NOTE, b"new", if_match=sha_of(b"old"))
    monkeypatch.undo()
    assert files.read(e.pv, e.cache, NOTE)[0] == b"old"
    assert os.listdir(e.pv.tmp_dir) == []


_KILL_SCRIPT = textwrap.dedent("""
    import os, signal, sys
    sys.path.insert(0, sys.argv[1])
    from cloud.private import files, vaults
    pv = vaults.locate(sys.argv[2], sys.argv[3])
    cache = files.CacheRegistry().get(sys.argv[3])
    real_write = os.write
    state = {"n": 0}
    def half_write(fd, data):
        # 只写一半就被杀
        if len(data) > 1000:
            real_write(fd, bytes(data[: len(data) // 2]))
            os.kill(os.getpid(), signal.SIGKILL)
        return real_write(fd, data)
    files.os.write = half_write
    files.write(pv, cache, sys.argv[4], b"N" * 100000, if_match=sys.argv[5])
""")


def test_写_中途被杀_不留半个文件(env, tmp_path):
    e = env[A]
    old = write(e, NOTE, b"old content", if_none_match=True)
    script = tmp_path / "kill.py"
    script.write_text(_KILL_SCRIPT, encoding="utf-8")
    p = subprocess.run([sys.executable, str(script), str(ROOT), e.pv.data_root, A, NOTE, old["sha"]],
                       capture_output=True, timeout=60)
    assert p.returncode == -9, p.stderr.decode(errors="replace")
    assert files.read(e.pv, e.cache, NOTE)[0] == b"old content"
    assert [x["path"] for x in files.list_files(e.pv, e.cache)["files"]] == [NOTE]
    # 半个临时文件只留在 tmp/，不在库里
    left = os.listdir(e.pv.tmp_dir)
    assert len(left) == 1 and left[0].endswith(".tmp")
    for dirpath, _, names in os.walk(e.pv.vault_root):
        assert not any(n.endswith(".tmp") for n in names), dirpath
    # 锁随进程释放：之后照常能写
    write(e, NOTE, b"after", if_match=old["sha"])


# ---------------------------------------------------------------- 两个进程同时写

_RACE_SCRIPT = textwrap.dedent("""
    import json, os, sys, time
    sys.path.insert(0, sys.argv[1])
    from cloud.private import files, vaults
    pv = vaults.locate(sys.argv[2], sys.argv[3])
    cache = files.CacheRegistry().get(sys.argv[3])
    go = sys.argv[4]
    while not os.path.exists(go):
        time.sleep(0.001)
    kw = {"if_none_match": True} if sys.argv[6] == "-" else {"if_match": sys.argv[6]}
    try:
        r = files.write(pv, cache, sys.argv[5], ("from %d" % os.getpid()).encode() * 2000, **kw)
        print(json.dumps({"ok": r["sha"]}))
    except files.PreconditionFailed as e:
        print(json.dumps({"412": e.current_sha}))
""")


@pytest.mark.parametrize("mode", ["create", "overwrite"])
def test_两个进程同时写同一个文件_只有一个成功_另一个412(env, tmp_path, mode):
    e = env[A]
    cond = "-"
    if mode == "overwrite":
        cond = write(e, NOTE, b"base", if_none_match=True)["sha"]
    script = tmp_path / "race.py"
    script.write_text(_RACE_SCRIPT, encoding="utf-8")
    go = tmp_path / "go"
    for _round in range(3):
        if go.exists():
            go.unlink()
        procs = [subprocess.Popen([sys.executable, str(script), str(ROOT), e.pv.data_root, A, str(go), NOTE, cond],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        time.sleep(0.3)
        go.write_text("go")
        results = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            assert p.returncode == 0, err.decode(errors="replace")
            results.append(json.loads(out))
        oks = [r["ok"] for r in results if "ok" in r]
        fails = [r["412"] for r in results if "412" in r]
        assert len(oks) == 1 and len(fails) == 1, results
        assert fails[0] == oks[0]                       # 后到的看到的是先到的写进去的那份
        data, sha = files.read(e.pv, e.cache, NOTE)
        assert sha == oks[0]
        cond = sha if mode == "overwrite" else cond
        if mode == "create":
            files.delete(e.pv, e.cache, NOTE, if_match=sha)


# ---------------------------------------------------------------- 删

def test_删_进回收区_库里没了_内容没丢(env):
    e = env[A]
    r = write(e, NOTE, "要删的".encode(), if_none_match=True)
    out = files.delete(e.pv, e.cache, NOTE, if_match=r["sha"], now=1_800_000_000)
    assert not os.path.lexists(os.path.join(e.pv.vault_root, NOTE))
    assert out["trash"].startswith("trash/2027-01-15/")
    moved = pathlib.Path(e.pv.root) / out["trash"]
    assert moved.read_bytes() == "要删的".encode()
    origin = json.loads((moved.parent / files.ORIGIN_FILE).read_text("utf-8"))
    assert origin == {"path": NOTE, "sha": r["sha"], "size": len("要删的".encode()), "deleted_at": 1_800_000_000}
    assert stat.S_IMODE(moved.parent.stat().st_mode) == 0o700
    assert files.list_files(e.pv, e.cache)["files"] == []
    with pytest.raises(ApiError) as ex:
        files.read(e.pv, e.cache, NOTE)
    assert code_of(ex) == (404, "not_found")


def test_删_重名的不互相覆盖(env):
    e = env[A]
    shas = []
    for i in range(3):
        content = f"第 {i} 版".encode()
        r = write(e, NOTE, content, if_none_match=True)
        files.delete(e.pv, e.cache, NOTE, if_match=r["sha"], now=1_800_000_000)   # 同一秒
        shas.append(r["sha"])
    found = sorted(p for p in pathlib.Path(e.pv.trash_dir).rglob("同名.md"))
    assert len(found) == 3
    assert sorted(sha_of(p.read_bytes()) for p in found) == sorted(shas)


def test_删_要带条件_条件不对不动_不在404(env):
    e = env[A]
    r = write(e, NOTE, b"keep", if_none_match=True)
    with pytest.raises(ApiError) as ex:
        files.delete(e.pv, e.cache, NOTE, if_match=None)
    assert code_of(ex) == (428, "precondition_required")
    with pytest.raises(files.PreconditionFailed) as ex:
        files.delete(e.pv, e.cache, NOTE, if_match="0" * 40)
    assert ex.value.current_sha == r["sha"]
    with pytest.raises(ApiError) as ex:
        files.delete(e.pv, e.cache, "Spark/笔记/不在.md", if_match=r["sha"])
    assert code_of(ex) == (404, "not_found")
    with pytest.raises(ApiError) as ex:
        files.delete(e.pv, e.cache, "Spark/笔记/没有的夹/a.md", if_match=r["sha"])
    assert code_of(ex) == (404, "not_found")
    assert files.read(e.pv, e.cache, NOTE)[0] == b"keep"
    assert list(pathlib.Path(e.pv.trash_dir).rglob("*.md")) == []


def test_模块里没有删除用户文件的调用():
    """删除只有一种：rename 进回收区。唯一的 unlink 在 _drop_tmp 里，只对 tmp/ 的描述符。"""
    import ast
    for mod in (files, vaults):
        tree = ast.parse(pathlib.Path(mod.__file__).read_text(encoding="utf-8"))
        calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if name in ("unlink", "remove", "rmdir", "rmtree", "removedirs", "truncate", "ftruncate"):
                    calls.append((node.lineno, name))
        if mod is files:
            src = pathlib.Path(mod.__file__).read_text(encoding="utf-8").splitlines()
            assert len(calls) == 1 and calls[0][1] == "unlink", calls
            assert "dir_fd=tmp_fd" in src[calls[0][0] - 1]
        else:
            assert calls == [], calls


# ---------------------------------------------------------------- 符号链接和越界

def _put_secret(env):
    for acc in (A, B, C):
        write(env[acc], NOTE, f"暗号-{acc}".encode(), if_none_match=True)
        write(env[acc], f"Spark/笔记/只有{acc[:4]}.md", f"独有-{acc}".encode(), if_none_match=True)


def test_符号链接_读写删清单都到不了别人的库(env, data_root):
    _put_secret(env)
    a, b = env[A], env[B]
    b_note = os.path.join(b.pv.vault_root, NOTE)
    b_dir = os.path.join(b.pv.vault_root, "Spark", "笔记")
    os.symlink(b_note, os.path.join(a.pv.vault_root, "Spark/笔记/链到B.md"))
    os.symlink(b_dir, os.path.join(a.pv.vault_root, "Spark/笔记/链到B夹"))
    os.symlink(b.pv.root, os.path.join(a.pv.vault_root, "Spark/剪藏/整个B"))
    os.symlink(os.path.join(a.pv.vault_root, NOTE), os.path.join(a.pv.vault_root, "Spark/笔记/库内链接.md"))
    before_b = snapshot(pathlib.Path(b.pv.root))
    before_c = snapshot(pathlib.Path(env[C].pv.root))
    b_sha = sha_of(f"暗号-{B}".encode())

    for rel in ("Spark/笔记/链到B.md", "Spark/笔记/链到B夹/同名.md", "Spark/剪藏/整个B/vault/Spark/笔记/同名.md",
                "Spark/笔记/库内链接.md"):
        with pytest.raises(ApiError) as ex:
            files.read(a.pv, a.cache, rel)
        assert ex.value.status in (400, 404), rel
        with pytest.raises(ApiError) as ex:
            write(a, rel, b"overwrite", if_match=b_sha)
        assert ex.value.status in (400, 409), rel
        with pytest.raises(ApiError) as ex:
            write(a, rel, b"create", if_none_match=True)
        assert ex.value.status in (400, 409), rel
        with pytest.raises(ApiError) as ex:
            files.delete(a.pv, a.cache, rel, if_match=b_sha)
        assert ex.value.status in (400, 404), rel
    for rel in ("Spark/笔记/链到B夹/新.md", "Spark/剪藏/整个B/vault/Spark/笔记/新.md"):
        with pytest.raises(ApiError) as ex:
            write(a, rel, b"new", if_none_match=True)
        assert ex.value.status in (400, 409), rel

    listed = files.list_files(a.pv, a.cache)["files"]
    assert sorted(x["path"] for x in listed) == sorted([NOTE, f"Spark/笔记/只有{A[:4]}.md"])
    assert all(x["sha"] != b_sha for x in listed)
    assert snapshot(pathlib.Path(b.pv.root)) == before_b
    assert snapshot(pathlib.Path(env[C].pv.root)) == before_c
    # 链接本身也没被动
    assert os.path.islink(os.path.join(a.pv.vault_root, "Spark/笔记/链到B.md"))


def test_核对和打开之间换成符号链接_写删读都到不了库外(env, monkeypatch):
    """在 sandbox.resolve 核对完之后，把路径上的一级文件夹换成指向 B 的符号链接（模拟竞态）。"""
    _put_secret(env)
    a, b = env[A], env[B]
    write(a, "Spark/笔记/夹/x.md", b"mine", if_none_match=True)
    before_b = snapshot(pathlib.Path(b.pv.root))
    real_resolve = files.sandbox.resolve
    folder = os.path.join(a.pv.vault_root, "Spark/笔记/夹")
    moved = folder + "-移走"

    def swapping_resolve(root, rel, **kw):
        out = real_resolve(root, rel, **kw)
        if os.path.isdir(folder) and not os.path.islink(folder):
            os.rename(folder, moved)
            os.symlink(os.path.join(b.pv.vault_root, "Spark/笔记"), folder)
        return out

    def restore():
        if os.path.islink(folder):
            os.unlink(folder)          # 测试自己放的链接
            os.rename(moved, folder)

    monkeypatch.setattr(files.sandbox, "resolve", swapping_resolve)
    b_sha = sha_of(f"暗号-{B}".encode())
    calls = [
        (lambda: write(a, "Spark/笔记/夹/同名.md", b"evil", if_match=b_sha), 409),
        (lambda: write(a, "Spark/笔记/夹/新.md", b"evil", if_none_match=True), 409),
        (lambda: write(a, "Spark/笔记/夹/子/新.md", b"evil", if_none_match=True), 409),
        (lambda: files.delete(a.pv, a.cache, "Spark/笔记/夹/同名.md", if_match=b_sha), 404),
        (lambda: files.read(a.pv, a.cache, "Spark/笔记/夹/同名.md"), 404),
    ]
    for call, status in calls:
        restore()
        with pytest.raises(ApiError) as ex:
            call()
        assert ex.value.status == status
        assert os.path.islink(folder)      # 换链接确实发生在核对之后
    restore()
    assert snapshot(pathlib.Path(b.pv.root)) == before_b
    assert list(pathlib.Path(a.pv.trash_dir).rglob("*.md")) == []


def test_回收区或临时区被换成符号链接_删写都不落到外面(env, tmp_path):
    a = env[A]
    r = write(a, NOTE, b"x", if_none_match=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.rename(a.pv.trash_dir, a.pv.trash_dir + "-old")
    os.symlink(outside, a.pv.trash_dir)
    with pytest.raises(ApiError) as ex:
        files.delete(a.pv, a.cache, NOTE, if_match=r["sha"])
    assert code_of(ex) == (503, "private_unavailable")
    assert files.read(a.pv, a.cache, NOTE)[0] == b"x"
    os.rename(a.pv.tmp_dir, a.pv.tmp_dir + "-old")
    os.symlink(outside, a.pv.tmp_dir)
    with pytest.raises(ApiError) as ex:
        write(a, NOTE, b"y", if_match=r["sha"])
    assert code_of(ex) == (503, "private_unavailable")
    assert os.listdir(outside) == []
    assert files.read(a.pv, a.cache, NOTE)[0] == b"x"


def test_库目录本身是符号链接_一律503(env, tmp_path):
    a = env[A]
    outside = tmp_path / "outside"
    (outside / "Spark" / "笔记").mkdir(parents=True)
    (outside / "Spark" / "笔记" / "同名.md").write_text("外面的", encoding="utf-8")
    os.rename(a.pv.vault_root, a.pv.vault_root + "-old")
    os.symlink(outside, a.pv.vault_root)
    for call in (lambda: files.read(a.pv, a.cache, NOTE), lambda: files.list_files(a.pv, a.cache),
                 lambda: write(a, NOTE, b"x", if_match=sha_of("外面的".encode())),
                 lambda: files.delete(a.pv, a.cache, NOTE, if_match=sha_of("外面的".encode()))):
        with pytest.raises(ApiError) as ex:
            call()
        assert code_of(ex) == (503, "private_unavailable")
    assert (outside / "Spark" / "笔记" / "同名.md").read_text("utf-8") == "外面的"


def test_读_点开头和临时文件不给_不是普通文件404(env):
    a = env[A]
    with pytest.raises(ApiError) as ex:
        files.read(a.pv, a.cache, "Spark/报告/.layout")
    assert ex.value.status == 400
    pathlib.Path(a.pv.vault_root, "Spark/笔记/x.tmp").write_text("t")
    with pytest.raises(ApiError) as ex:
        files.read(a.pv, a.cache, "Spark/笔记/x.tmp")
    assert ex.value.status == 404
    os.mkfifo(os.path.join(a.pv.vault_root, "Spark/笔记/管道.md"))
    with pytest.raises(ApiError) as ex:
        files.read(a.pv, a.cache, "Spark/笔记/管道.md")
    assert ex.value.status == 404
    with pytest.raises(ApiError) as ex:
        write(a, "Spark/笔记/管道.md", b"x", if_none_match=True)
    assert code_of(ex) == (409, "not_regular")
    with pytest.raises(ApiError) as ex:
        files.read(a.pv, a.cache, "Spark/笔记")
    assert ex.value.status == 404
    assert files.list_files(a.pv, a.cache)["files"] == []


def test_路径上一级是文件_写回409(env):
    a = env[A]
    write(a, "Spark/笔记/f.md", b"x", if_none_match=True)
    with pytest.raises(ApiError) as ex:
        write(a, "Spark/笔记/f.md/g.md", b"x", if_none_match=True)
    assert code_of(ex) == (409, "path_conflict")


# ---------------------------------------------------------------- 缓存按账号

def test_缓存按账号分开_同名文件不串(env):
    _put_secret(env)
    reg = env["reg"]
    assert reg.get(A) is env[A].cache and reg.get(A) is not reg.get(B)
    # 先 B 后 A，专门抓缓存串号
    for acc in (B, A, C, B):
        e = env[acc]
        listing = {x["path"]: x["sha"] for x in files.list_files(e.pv, e.cache)["files"]}
        assert listing[NOTE] == sha_of(f"暗号-{acc}".encode())
        assert files.read(e.pv, e.cache, NOTE)[0] == f"暗号-{acc}".encode()
    assert set(env[A].cache.sha) == {NOTE, f"Spark/笔记/只有{A[:4]}.md"}


def test_拿别人的缓存配自己的库_抛错(env):
    with pytest.raises(ValueError):
        files.list_files(env[A].pv, env[B].cache)
    with pytest.raises(ValueError):
        write(SimpleNamespace(pv=env[A].pv, cache=env[B].cache), NOTE, b"x", if_none_match=True)


# ---------------------------------------------------------------- 全局读取的替身

def test_全局读取一调就抛错的替身开着_整套流程照常(data_root, monkeypatch):
    guards = install_guards(monkeypatch)
    reg = files.CacheRegistry()
    pv = vaults.locate(str(data_root), A)
    vaults.ensure(pv)
    cache = reg.get(A)
    r = files.write(pv, cache, NOTE, b"guarded", if_none_match=True)
    files.list_files(pv, cache)
    files.read(pv, cache, NOTE)
    r2 = files.write(pv, cache, NOTE, b"guarded 2", if_match=r["sha"])
    files.usage(pv, cache, fresh=True)
    files.delete(pv, cache, NOTE, if_match=r2["sha"])
    assert guards.hits == [] and guards.spawned == []


# ---------------------------------------------------------------- 配置

def test_配置_默认值_环境变量_文件(tmp_path):
    root = tmp_path / "d"
    root.mkdir()
    cfg = config.load(SimpleNamespace(data_root=str(root)), {})
    p = config.load_private(cfg, {})
    assert (p.quota_mb, p.file_mb) == (2048, 8)
    assert (p.image_mb, p.pdf_mb) == (20, 50)
    assert p.sources == {"private_quota_mb": "default", "private_file_mb": "default", "private_max_entries": "default",
                         "private_image_mb": "default", "private_pdf_mb": "default",
                         "private_trash_days": "default", "private_transcribe_model": "default"}
    assert p.trash_days == 30
    (root / "cloud.json").write_text(json.dumps({"private_quota_mb": 100, "private_file_mb": 2}), encoding="utf-8")
    cfg = config.load(SimpleNamespace(data_root=str(root)), {})
    p = config.load_private(cfg, {})
    assert (p.quota_mb, p.file_mb) == (100, 2)
    p = config.load_private(cfg, {config.ENV_PRIVATE_QUOTA_MB: "300"})
    assert (p.quota_mb, p.sources["private_quota_mb"]) == (300, "env")
    lim = files.Limits.from_mb(p.quota_mb, p.file_mb)
    assert (lim.quota_bytes, lim.file_max_bytes) == (300 * files.MB, 2 * files.MB)
    # v0.4 第 2 批：图片、PDF 两项，环境变量 SPARK_CLOUD_PRIVATE_IMAGE_MB、SPARK_CLOUD_PRIVATE_PDF_MB
    (root / "cloud.json").write_text(json.dumps({"private_image_mb": 5, "private_pdf_mb": 6}), encoding="utf-8")
    p = config.load_private(config.load(SimpleNamespace(data_root=str(root)), {}), {})
    assert (p.image_mb, p.pdf_mb, p.sources["private_pdf_mb"]) == (5, 6, "file")
    p = config.load_private(cfg, {"SPARK_CLOUD_PRIVATE_IMAGE_MB": "7", "SPARK_CLOUD_PRIVATE_PDF_MB": "9"})
    assert (p.image_mb, p.pdf_mb, p.sources["private_image_mb"]) == (7, 9, "env")
    lim = files.Limits.from_mb(p.quota_mb, p.file_mb, image_mb=p.image_mb, pdf_mb=p.pdf_mb)
    assert lim.upload_types() == {".md": 8 * files.MB, ".png": 7 * files.MB, ".jpg": 7 * files.MB,
                                  ".jpeg": 7 * files.MB, ".gif": 7 * files.MB, ".webp": 7 * files.MB,
                                  ".pdf": 9 * files.MB}


@pytest.mark.parametrize("key, value", [("private_quota_mb", 0), ("private_quota_mb", "x"),
                                        ("private_file_mb", 65), ("private_file_mb", True),
                                        ("private_image_mb", 0), ("private_pdf_mb", "x"), ("private_pdf_mb", 1025)])
def test_配置_写错了报错(tmp_path, key, value):
    root = tmp_path / "d"
    root.mkdir()
    (root / "cloud.json").write_text(json.dumps({key: value}), encoding="utf-8")
    cfg = config.load(SimpleNamespace(data_root=str(root)), {})
    with pytest.raises(config.ConfigError):
        config.load_private(cfg, {})


# ---------------------------------------------------------------- 边界

def test_worker和processing不导入private():
    # 只开一个口子：cloud/worker/private_trash.py（每天清回收区和临时文件）。私有工作台是单独的进程（cloud/workbench/）。
    # 细的检查在 test_cloud_isolation.py
    from tests.test_cloud_boundary import _py, hits
    bad = {}
    for sub in ("worker", "processing"):
        for p in _py(ROOT / "cloud" / sub):
            h = hits(p, "cloud.private")
            if h and p != ROOT / "cloud" / "worker" / "private_trash.py":
                bad[str(p)] = h
    assert bad == {}


def test_private不导入apps和个人版的同步模块():
    from tests.test_cloud_boundary import _py, hits
    forbidden = ("apps", "server", "core.remote_tasks", "core.cable_sync", "core.github_sync", "core.paths",
                 "core.settings", "core.vault", "cloud.processing", "cloud.worker")
    bad = {str(p): h for p in _py(ROOT / "cloud" / "private") if (h := hits(p, forbidden))}
    assert bad == {}


# ---------------------------------------------------------------- 审查后补的

def test_没建过库的账号_读写删都回503_不顺手建目录(data_root):
    reg = files.CacheRegistry()
    pv = vaults.locate(str(data_root), A)
    cache = reg.get(A)
    for call in (lambda: files.write(pv, cache, NOTE, b"x", if_none_match=True),
                 lambda: files.delete(pv, cache, NOTE, if_match="0" * 40),
                 lambda: files.read(pv, cache, NOTE),
                 lambda: files.list_files(pv, cache)):
        with pytest.raises(ApiError) as ex:
            call()
        assert code_of(ex) == (503, "private_unavailable")
    assert os.listdir(data_root / "users") == []


def test_新建时锁外冒出同名文件_不被盖掉_回412(env, monkeypatch):
    a = env[A]
    target = pathlib.Path(a.pv.vault_root) / NOTE
    real_link = os.link

    def racing_link(src, dst, **kw):
        target.write_bytes(b"foreign")        # 模拟不拿锁的写入方抢先放了同名文件
        return real_link(src, dst, **kw)

    monkeypatch.setattr(files.os, "link", racing_link)
    with pytest.raises(files.PreconditionFailed) as ex:
        write(a, NOTE, b"mine", if_none_match=True)
    monkeypatch.undo()
    assert ex.value.current_sha == sha_of(b"foreign")
    assert target.read_bytes() == b"foreign"
    assert os.listdir(a.pv.tmp_dir) == []


def test_回收区的日期目录是符号链接_删回503_不动(env, tmp_path):
    a = env[A]
    r = write(a, NOTE, b"x", if_none_match=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    day = time.strftime("%Y-%m-%d", time.gmtime(1_800_000_000))
    os.symlink(outside, os.path.join(a.pv.trash_dir, day))
    with pytest.raises(ApiError) as ex:
        files.delete(a.pv, a.cache, NOTE, if_match=r["sha"], now=1_800_000_000)
    assert code_of(ex) == (503, "private_unavailable")
    assert os.listdir(outside) == []
    assert files.read(a.pv, a.cache, NOTE)[0] == b"x"


def test_配置_转写模型名_可写在cloud_json_坏名字被拒(tmp_path):
    import json
    root = tmp_path / "d"
    root.mkdir()
    (root / "cloud.json").write_text(json.dumps({"private_transcribe_model": "my-asr.v2"}), encoding="utf-8")
    cfg = config.load(SimpleNamespace(data_root=str(root)), {})
    assert config.load_private(cfg, {}).transcribe_model == "my-asr.v2"
    with pytest.raises(config.ConfigError):
        config.load_private(cfg, {config.ENV_PRIVATE_TRANSCRIBE_MODEL: "bad name;rm"})
