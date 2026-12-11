"""services/yt-dlp/server.py：密钥、链接校验、下载（用假的 yt-dlp 脚本）、大小上限、不留半个文件。不联网、不写真目录。"""
import importlib.util
import json
import os
import stat
import threading
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = "k" * 48


def _fake_ytdlp(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def svc(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("ytdlp_server", os.path.join(ROOT, "services", "yt-dlp", "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    keyfile = tmp_path / ".api_key"
    keyfile.write_text(KEY)
    monkeypatch.setattr(mod, "KEY_FILE", str(keyfile))
    monkeypatch.setattr(mod, "DOWNLOADS", str(tmp_path / "downloads"))
    (tmp_path / "downloads").mkdir()
    fake = tmp_path / "fake-yt-dlp"
    # 假 yt-dlp：-o 的下一个参数是输出模板，把 %(id)s.%(ext)s 换成 1.mp4，写 FAKE_SIZE 字节
    _fake_ytdlp(fake, 'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done\n'
                      'f="${out/\\%(id)s.\\%(ext)s/1.mp4}"\nhead -c "${FAKE_SIZE:-1000}" /dev/zero > "$f"\n')
    monkeypatch.setattr(mod, "YTDLP", str(fake))
    srv = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mod.base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield mod
    srv.shutdown()


def call(svc, method, path, body=None, key=KEY):
    h = {"Content-Type": "application/json"}
    if key:
        h["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(svc.base + path, method=method, headers=h, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def wait(svc, job_id):
    import time
    for _ in range(100):
        code, st = call(svc, "GET", "/jobs/" + job_id)
        if st["status"] != "running":
            return st
        time.sleep(0.05)
    raise AssertionError("没做完")


def test_health不要密钥_其余要(svc):
    assert call(svc, "GET", "/health", key="")[0] == 200
    assert call(svc, "POST", "/download", {"url": "https://x.com/u/status/1", "max_bytes": 10}, key="")[0] == 401
    assert call(svc, "POST", "/download", {"url": "https://x.com/u/status/1", "max_bytes": 10}, key="wrong")[0] == 401
    assert call(svc, "GET", "/jobs/" + "0" * 32, key="")[0] == 401
    assert call(svc, "GET", "/jobs/" + "0" * 32)[0] == 404


@pytest.mark.parametrize("url", ["", "http://x.com/u/status/1", "https://evil.com/u/status/1", "https://x.com.evil.com/u/status/1",
                                 "https://x.com/u/status/abc", "file:///etc/passwd", "https://x.com/u", "https://youtube.com/watch?v=1"])
def test_只收推文链接(svc, url):
    assert call(svc, "POST", "/download", {"url": url, "max_bytes": 10})[0] == 400


def test_max_bytes要正整数(svc):
    for bad in (0, -1, "10", None, True):
        assert call(svc, "POST", "/download", {"url": "https://x.com/u/status/1", "max_bytes": bad})[0] == 400


def test_下载成功_文件在暂存目录(svc):
    code, j = call(svc, "POST", "/download", {"url": "https://x.com/u/status/1?s=20", "max_bytes": 10_000})
    assert code == 202
    st = wait(svc, j["id"])
    assert st["status"] == "done" and st["file"].endswith("/1.mp4")
    assert os.path.getsize(os.path.join(svc.DOWNLOADS, st["file"])) == 1000


def test_超过上限_报错_不留文件(svc, monkeypatch):
    monkeypatch.setenv("FAKE_SIZE", "5000")
    code, j = call(svc, "POST", "/download", {"url": "https://twitter.com/i/status/9", "max_bytes": 2000})
    st = wait(svc, j["id"])
    assert st["status"] == "error" and "超过" in st["error"]
    assert os.listdir(svc.DOWNLOADS) == []


def test_没有yt_dlp_说清楚(svc, monkeypatch):
    monkeypatch.setattr(svc, "YTDLP", "/不存在/yt-dlp")
    code, j = call(svc, "POST", "/download", {"url": "https://x.com/u/status/1", "max_bytes": 1000})
    st = wait(svc, j["id"])
    assert st["status"] == "error" and "install.sh" in st["error"]


def test_不用cookie_不读用户配置():
    src = open(os.path.join(ROOT, "services", "yt-dlp", "server.py"), encoding="utf-8").read()
    assert "--ignore-config" in src and "cookies" not in src.replace("不用 cookie", "").replace("--cookies*", "")
