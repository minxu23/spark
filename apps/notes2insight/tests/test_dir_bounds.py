"""请求里的笔记库（root）和输出目录（output_dir）的底线检查：
不能是根目录、主目录本身、系统目录，必须是存在的目录，软链接不能带出去，读文件只读笔记文本。
界面上手填的笔记库、库外的输出目录、上传会话的临时目录仍然要能用。"""

import os
import time
from unittest import mock

import pytest

from apps.notes2insight import pipeline, server, uploads


@pytest.fixture(autouse=True)
def _不许扫描危险目录(monkeypatch):
    """检查失效时（比如手工改坏来验证测试）不能真去遍历根目录或系统目录：
    扫到这些就直接报错，让测试快速失败。"""
    real_scan = server.vault.scan
    tmp_base = os.path.realpath(__import__("tempfile").gettempdir())

    def guarded(root, **kw):
        real = os.path.realpath(os.path.expanduser(root))
        home = os.path.realpath(os.path.expanduser("~"))
        if real in (os.sep, home) or any(server._within(real, d) for d in server._SYSTEM_DIRS) and \
                not real.startswith(tmp_base):
            raise AssertionError(f"不该扫描：{real}")
        return real_scan(root, **kw)

    monkeypatch.setattr(server.vault, "scan", guarded)


@pytest.fixture
def client():
    return server.app.test_client()


def _笔记库(tmp_path, name="库"):
    root = tmp_path / name
    root.mkdir()
    (root / "a.md").write_text("# 甲\n正文", encoding="utf-8")
    return root


# ---------------------------------------------------------------- 拒绝

def test_root是根目录_拒绝(client):
    r = client.get("/api/notes", query_string={"root": "/"})
    assert r.status_code == 400
    assert "/" in r.get_json()["error"]


def test_root是主目录本身_拒绝_主目录下的子目录可以(client, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "笔记").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    assert client.get("/api/notes", query_string={"root": "~"}).status_code == 400
    assert client.get("/api/notes", query_string={"root": str(home)}).status_code == 400
    assert client.get("/api/notes", query_string={"root": "~/笔记"}).status_code == 200


@pytest.mark.parametrize("path", ["/etc", "/Library", "/usr", "/private", "/Volumes", "/tmp", "/var"])
def test_root是系统目录_拒绝(client, path):
    r = client.get("/api/notes", query_string={"root": path})
    assert r.status_code == 400, path
    assert "系统目录" in r.get_json()["error"]


def test_输出目录指向系统目录的软链_拒绝(client, tmp_path, monkeypatch):
    # 把本机临时目录指到 tmp_path 的真实路径：软链所在的位置本身是放行的，
    # 只有先解开软链、看它指向的 /etc，才会被拒绝（只做 abspath 就会放行）
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: os.path.realpath(str(tmp_path)))
    link = tmp_path / "看起来无害"
    os.symlink("/etc", str(link))
    r = client.get("/api/reports", query_string={"output_dir": str(link)})
    assert r.status_code == 400
    assert "系统目录" in r.get_json()["error"]


def test_root不存在_拒绝(client, tmp_path):
    r = client.get("/api/notes", query_string={"root": str(tmp_path / "没有这个目录")})
    assert r.status_code == 400
    assert "目录不存在" in r.get_json()["error"]


def test_root是文件不是目录_拒绝(client, tmp_path):
    f = tmp_path / "x.md"
    f.write_text("x", encoding="utf-8")
    assert client.get("/api/notes", query_string={"root": str(f)}).status_code == 400


def test_输出目录的上一级也不存在_拒绝(client, tmp_path):
    r = client.get("/api/reports", query_string={"output_dir": str(tmp_path / "没有" / "更深")})
    assert r.status_code == 400
    assert "目录不存在" in r.get_json()["error"]


def test_生成报告_root和输出目录都过底线检查(client, tmp_path):
    root = _笔记库(tmp_path)
    with mock.patch.object(pipeline, "run", side_effect=AssertionError("不该开始")):
        for body in ({"root": "/", "output_dir": str(root)},
                     {"root": str(root), "output_dir": "/etc"},
                     {"root": str(root), "output_dir": str(tmp_path / "没有" / "更深")}):
            r = client.post("/api/run", json={"notes": ["a.md"], "backend": "api", "api_key": "k", **body})
            assert r.status_code == 400, body


def test_检索_root是根目录_拒绝(client):
    with mock.patch.object(server.search, "find", side_effect=AssertionError("不该开始")):
        r = client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k", "root": "/"})
    assert r.status_code == 400


def test_演示_输出目录是系统目录_拒绝(client, tmp_path):
    root = _笔记库(tmp_path)
    r = client.post("/api/deck", json={"path": str(root / "a.md"), "root": str(root), "output_dir": "/etc",
                                       "backend": "api", "api_key": "k"})
    assert r.status_code == 400


def test_预览_软链接指向库外_拒绝(client, tmp_path):
    root = _笔记库(tmp_path)
    secret = tmp_path / "库外.md"
    secret.write_text("机密", encoding="utf-8")
    os.symlink(str(secret), str(root / "链.md"))
    r = client.get("/api/preview", query_string={"root": str(root), "path": "链.md"})
    assert r.status_code == 400
    assert "机密" not in r.get_data(as_text=True)


def test_预览_非笔记文件_拒绝(client, tmp_path):
    root = _笔记库(tmp_path)
    (root / "id_rsa.pem").write_text("私钥", encoding="utf-8")
    r = client.get("/api/preview", query_string={"root": str(root), "path": "id_rsa.pem"})
    assert r.status_code == 400
    assert "私钥" not in r.get_data(as_text=True)


def test_读报告_软链接的主题目录带不出输出目录(tmp_path):
    out = tmp_path / "输出"
    out.mkdir()
    outside = tmp_path / "别处"
    outside.mkdir()
    (outside / "技术洞察报告_x.md").write_text("# x", encoding="utf-8")
    os.symlink(str(outside), str(out / "主题"))
    with pytest.raises(ValueError):
        server._safe_report_path(str(out / "主题" / "技术洞察报告_x.md"), "", str(out))


def test_读报告_不是md_拒绝(tmp_path):
    out = tmp_path / "输出"
    out.mkdir()
    (out / "笔记.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        server._safe_report_path(str(out / "笔记.txt"), "", str(out))


def test_读报告_输出目录是系统目录_拒绝(tmp_path, monkeypatch):
    # 真系统目录里放不了测试文件：把 tmp_path 下的一个目录临时当成"系统目录"，里面放一份真的 .md
    sysdir = tmp_path / "系统"
    sysdir.mkdir()
    (sysdir / "报告.md").write_text("# x", encoding="utf-8")
    monkeypatch.setattr(server, "_SYSTEM_DIRS", (str(sysdir),))
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path / "别的临时目录"))
    with pytest.raises(ValueError, match="系统目录"):
        server._safe_report_path(str(sysdir / "报告.md"), "", str(sysdir))


# ---------------------------------------------------------------- 正常情况仍可用

def test_界面手填的库外笔记库能用(client, tmp_path):
    root = _笔记库(tmp_path, "手填的库")
    r = client.get("/api/notes", query_string={"root": str(root)})
    assert r.status_code == 200
    assert r.get_json()["count"] == 1
    r = client.get("/api/preview", query_string={"root": str(root), "path": "a.md"})
    assert r.status_code == 200
    assert "正文" in r.get_json()["text"]


def test_库外的自定义输出目录能用_目录还没建时上一级在就行(client, tmp_path):
    root = _笔记库(tmp_path)
    custom = tmp_path / "我的报告"        # 还没建，上一级 tmp_path 存在
    seen = {}

    def fake_run(cfg, progress):
        seen["out"] = cfg.output_dir
        return {"path": str(custom / "报告.md"), "content": "# 报", "filename": "报告.md"}

    with mock.patch.object(pipeline, "run", side_effect=fake_run):
        r = client.post("/api/run", json={"notes": ["a.md"], "backend": "api", "api_key": "k",
                                          "root": str(root), "output_dir": str(custom)})
        assert r.status_code == 200, r.get_json()
        job = r.get_json()["job_id"]
        for _ in range(250):
            if client.get(f"/api/progress/{job}").get_json()["done"]:
                break
            time.sleep(0.02)
    assert seen["out"] == str(custom)


def test_库外已有的输出目录能列出报告_也能读到(client, tmp_path):
    out = tmp_path / "我的报告"
    out.mkdir()
    (out / "报告.md").write_text("# 报", encoding="utf-8")
    r = client.get("/api/reports", query_string={"output_dir": str(out)})
    assert r.status_code == 200
    assert [x["name"] for x in r.get_json()["reports"]] == ["报告.md"]
    assert server._safe_report_path(str(out / "报告.md"), "", str(out)) == str(out / "报告.md")


def test_上传会话的目录当root能用_即使它不在临时目录下(client, tmp_path, monkeypatch):
    # 把"本机临时目录"改成别处，tmp_path 就不再被临时目录这条放行；
    # 这样能通过只可能是因为在 UPLOADS_ROOT 之下
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path / "别的临时目录"))
    monkeypatch.setattr(uploads, "UPLOADS_ROOT", str(tmp_path / "up"))
    session = tmp_path / "up" / ("a" * 32)
    session.mkdir(parents=True)
    (session / "导入.md").write_text("# 导入", encoding="utf-8")
    r = client.get("/api/notes", query_string={"root": str(session)})
    assert r.status_code == 200
    assert r.get_json()["count"] == 1
    # 对照：同样不在临时目录下、也不在上传目录下的 tmp_path 子目录，被当成系统目录拒绝
    other = tmp_path / "其它"
    other.mkdir()
    if server._within(str(other), "/private"):    # macOS：tmp_path 在 /private/var 下
        assert client.get("/api/notes", query_string={"root": str(other)}).status_code == 400


def test_设置里配的默认输出目录还没建出来也放行(client, tmp_path, monkeypatch):
    missing = tmp_path / "没有" / "更深" / "output"
    monkeypatch.setattr(server, "_default_output_dir", lambda: str(missing))
    assert server._out_dir({"output_dir": str(missing)}) == str(missing)
    assert server._out_dir({}) == str(missing)


# ---------------------------------------------------------------- /Volumes：本身和盘的根目录拒绝，盘里更深的可以

@pytest.fixture
def 假的外置盘(tmp_path, monkeypatch):
    """不碰真的 /Volumes：把挂载点换成 tmp_path 下的假目录，里面放一块"某盘"。"""
    volumes = tmp_path / "Volumes"
    disk = volumes / "某盘"
    (disk / "笔记库").mkdir(parents=True)
    (disk / "笔记库" / "a.md").write_text("# 甲", encoding="utf-8")
    monkeypatch.setattr(server, "_VOLUMES", str(volumes))
    return volumes


def test_Volumes本身_拒绝(client, 假的外置盘):
    r = client.get("/api/notes", query_string={"root": str(假的外置盘)})
    assert r.status_code == 400
    assert "系统目录" in r.get_json()["error"]


def test_盘的根目录_拒绝(client, 假的外置盘):
    r = client.get("/api/notes", query_string={"root": str(假的外置盘 / "某盘")})
    assert r.status_code == 400
    assert "系统目录" in r.get_json()["error"]


def test_盘下面的子目录_放行(client, 假的外置盘):
    r = client.get("/api/notes", query_string={"root": str(假的外置盘 / "某盘" / "笔记库")})
    assert r.status_code == 200
    assert r.get_json()["count"] == 1
    # 输出目录也一样：盘里还没建出来的下一层，上一级在就行
    assert server._out_dir({"output_dir": str(假的外置盘 / "某盘" / "笔记库" / "output")})


# ---------------------------------------------------------------- 大小写和 Unicode 写法：macOS 文件系统不分大小写

@pytest.mark.parametrize("path", [
    "/USR/bin", "/library", "/Private/etc", "/PRIVATE/var/db", "/system/Library",
    "/library/Keychains", "/Dev", "/Bin", "/ETC", "/Sbin", "/VAR", "/Tmp"])
def test_系统目录的大小写变体_拒绝(path):
    # 拒绝发生在"目录存不存在"之前，所以不依赖这台机器上 /USR 之类是否真的能解析到
    with pytest.raises(server.BadDir, match="系统目录"):
        server._check_dir(path)


def test_系统目录名单_大小写变体_拒绝_用假目录(tmp_path, monkeypatch):
    fake = tmp_path / "Sys" / "Etc"
    fake.mkdir(parents=True)
    monkeypatch.setattr(server, "_SYSTEM_DIRS", (str(fake),))
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path / "别的临时目录"))
    for variant in (str(fake), str(fake).swapcase(), str(fake).upper(), str(fake).lower(),
                    str(fake).upper() + "/子目录", str(fake).lower() + "/子目录"):
        with pytest.raises(server.BadDir, match="系统目录"):
            server._check_dir(variant)


def test_主目录的大小写变体_拒绝(tmp_path, monkeypatch):
    home = tmp_path / "Home" / "Minxu"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for variant in (str(home), str(home).upper(), str(home).lower(), str(home).swapcase()):
        with pytest.raises(server.BadDir, match="主目录"):
            server._check_dir(variant)


def test_Volumes本身的大小写变体_拒绝(tmp_path, monkeypatch):
    volumes = tmp_path / "Volumes"
    (volumes / "某盘" / "笔记库").mkdir(parents=True)
    monkeypatch.setattr(server, "_VOLUMES", str(volumes))
    for variant in (str(volumes).lower(), str(volumes).upper()):
        with pytest.raises(server.BadDir, match="系统目录"):
            server._check_dir(variant)


def test_盘的根目录的大小写变体_拒绝(tmp_path, monkeypatch):
    volumes = tmp_path / "Volumes"
    (volumes / "某盘" / "笔记库").mkdir(parents=True)
    monkeypatch.setattr(server, "_VOLUMES", str(volumes))
    for variant in (str(volumes).lower() + "/某盘", str(volumes).upper() + "/某盘"):
        with pytest.raises(server.BadDir, match="系统目录"):
            server._check_dir(variant)


def test_within_同名不同大小写算在里面_兄弟前缀仍不算():
    assert server._within("/A/B/c", "/a/b")
    assert server._within("/A/B", "/a/b")
    assert not server._within("/A/Bc", "/a/b")
    assert not server._strictly_within("/A/B", "/a/b")
    assert server._strictly_within("/A/B/c", "/a/b")


def test_norm_大小写和Unicode写法都折成同一个键():
    assert server._norm("/Users/ABC") == server._norm("/users/abc")
    assert server._norm("/x/é") == server._norm("/x/é")     # NFC：é 的两种写法


def test_上传目录的例外在大小写变体下仍放行(tmp_path, monkeypatch):
    up = tmp_path / "Up"
    session = up / ("a" * 32)
    session.mkdir(parents=True)
    variant = str(up).upper() + "/" + "a" * 32
    if not os.path.isdir(variant):
        pytest.skip("文件系统区分大小写，大小写变体指向另一个路径，没有「放行」可测")
    # 系统目录名单用「变体的写法」：只有例外也按 _norm 比较，才会放行
    monkeypatch.setattr(server, "_SYSTEM_DIRS", (str(tmp_path).upper(),))
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path / "别的临时目录"))
    monkeypatch.setattr(uploads, "UPLOADS_ROOT", str(up))
    assert server._check_dir(variant)


def test_临时目录的例外在大小写变体下仍放行(tmp_path, monkeypatch):
    tmpdir = tmp_path / "Tmp"
    (tmpdir / "x").mkdir(parents=True)
    variant = str(tmpdir).upper() + "/x"
    if not os.path.isdir(variant):
        pytest.skip("文件系统区分大小写，大小写变体指向另一个路径，没有「放行」可测")
    # 系统目录名单用「变体的写法」：只有例外也按 _norm 比较，才会放行
    monkeypatch.setattr(server, "_SYSTEM_DIRS", (str(tmp_path).upper(),))
    monkeypatch.setattr(uploads, "UPLOADS_ROOT", str(tmp_path / "别的上传目录"))
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmpdir))
    assert server._check_dir(variant)


def test_设置里的默认目录在大小写变体下仍放行(tmp_path, monkeypatch):
    missing = tmp_path / "Missing" / "更深" / "Out"
    monkeypatch.setattr(server, "_default_output_dir", lambda: str(missing))
    # 纯字符串比较，不需要这个目录存在，所以文件系统区不区分大小写都能测
    assert server._out_dir({"output_dir": str(missing).upper()})
    assert server._out_dir({"output_dir": str(missing).lower()})


# ---------------------------------------------------------------- /api/deck：默认输出目录上一级不存在时也能读库里的报告

def test_默认输出目录上一级不存在_读库里的报告不被拒(tmp_path, monkeypatch):
    vault = tmp_path / "库"
    vault.mkdir()
    report = vault / "报告.md"
    report.write_text("# 报", encoding="utf-8")
    monkeypatch.setenv("SPARK_VAULT", str(vault))
    missing = tmp_path / "没有" / "更深" / "output"
    monkeypatch.setattr(server, "_default_output_dir", lambda: str(missing))
    assert server._safe_report_path(str(report), "", str(missing)) == os.path.realpath(str(report))
