#!/usr/bin/env python3
"""yt-dlp 下载服务（Spark 的外部工具，不是 Spark 的一部分；Spark 不导入它）。

只听 127.0.0.1，请求带 Bearer 密钥。只写自己的暂存目录（YTDLP_DOWNLOADS），不碰笔记库。
  POST /download   {"url": 推文链接, "max_bytes": 大小上限}  → {"id": 任务号}
  GET  /jobs/{id}  → {"status": running|done|error, "file": 暂存目录里的文件名（done 时）, "error": 原因（error 时）}
  GET  /health     → {"status": "ok"}（不要密钥）
不用 cookie（--ignore-config、不带 --cookies*）。大小上限由这里执行：yt-dlp 的 --max-filesize，
再加下载中盯着暂存文件，超过就杀掉并删掉不完整的文件。只收 x.com / twitter.com 的推文链接。只依赖标准库。
"""
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS = os.environ.get("YTDLP_DOWNLOADS") or os.path.join(HOME, "downloads")
PORT = int(os.environ.get("YTDLP_PORT") or 8791)
KEY_FILE = os.environ.get("YTDLP_KEY_FILE") or os.path.join(HOME, ".api_key")
YTDLP = os.environ.get("YTDLP_BIN") or "yt-dlp"
MAX_BYTES_CEILING = 1024 * 1024 * 1024     # 不管请求写多大，最多 1GB
KEEP_SECONDS = 3600                          # 暂存文件和任务记录留一小时
TIMEOUT_SECONDS = 1800
TWEET_RE = re.compile(r"^https://(?:www\.|mobile\.)?(?:x|twitter)\.com/[A-Za-z0-9_]{1,50}/status/(\d{1,25})(?:[/?#].*)?$|"
                      r"^https://(?:www\.)?(?:x|twitter)\.com/i/status/(\d{1,25})(?:[/?#].*)?$")

JOBS: dict = {}
LOCK = threading.Lock()
SLOT = threading.Semaphore(1)                # 一次只下一个


def tweet_id(url: str) -> str:
    m = TWEET_RE.match(url or "")
    return (m.group(1) or m.group(2)) if m else ""


def _set(job_id: str, **kw) -> None:
    with LOCK:
        JOBS[job_id].update(kw)


def _dir_bytes(path: str) -> int:
    total = 0
    for name in os.listdir(path):
        try:
            total += os.path.getsize(os.path.join(path, name))
        except OSError:
            pass
    return total


def run_job(job_id: str, url: str, max_bytes: int) -> None:
    work = os.path.join(DOWNLOADS, job_id)
    with SLOT:
        try:
            os.makedirs(work, exist_ok=True)
            cmd = [YTDLP, "--ignore-config", "--no-playlist", "--no-progress", "--restrict-filenames",
                   "-f", "best[ext=mp4]/bv*[ext=mp4]+ba[ext=m4a]/best",
                   "--merge-output-format", "mp4", "--max-filesize", str(max_bytes),
                   "-o", os.path.join(work, "%(id)s.%(ext)s"), url]
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            started = time.time()
            over = False
            while p.poll() is None:
                if _dir_bytes(work) > max_bytes:
                    over = True
                    p.kill()
                    break
                if time.time() - started > TIMEOUT_SECONDS:
                    p.kill()
                    _set(job_id, status="error", error="下载超时")
                    shutil.rmtree(work, ignore_errors=True)
                    return
                time.sleep(0.5)
            out = (p.communicate()[0] or "")[-400:].strip()
            files = [f for f in os.listdir(work) if f.endswith(".mp4")]
            if over or (files and os.path.getsize(os.path.join(work, files[0])) > max_bytes):
                _set(job_id, status="error", error=f"视频超过 {max_bytes // (1024 * 1024)} MB，没下")
            elif p.returncode == 0 and files:
                _set(job_id, status="done", file=f"{job_id}/{files[0]}")
                return
            elif "larger than max-filesize" in out or "File is larger" in out:
                _set(job_id, status="error", error=f"视频超过 {max_bytes // (1024 * 1024)} MB，没下")
            else:
                _set(job_id, status="error", error=("yt-dlp 没下成：" + out) if out else "yt-dlp 没下成")
        except FileNotFoundError:
            _set(job_id, status="error", error="没找到 yt-dlp，先运行 install.sh")
        except Exception as e:  # noqa: BLE001
            _set(job_id, status="error", error=f"{type(e).__name__}: {e}")
        shutil.rmtree(work, ignore_errors=True)   # 没成的一律不留文件


def sweep() -> None:
    now = time.time()
    with LOCK:
        old = [i for i, j in JOBS.items() if now - j["at"] > KEEP_SECONDS and j["status"] != "running"]
        for i in old:
            JOBS.pop(i)
    if os.path.isdir(DOWNLOADS):
        for name in os.listdir(DOWNLOADS):
            full = os.path.join(DOWNLOADS, name)
            try:
                if name not in JOBS and now - os.path.getmtime(full) > KEEP_SECONDS:
                    shutil.rmtree(full, ignore_errors=True)
            except OSError:
                pass


def load_key() -> str:
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class Handler(BaseHTTPRequestHandler):
    server_version = "ytdlp-service"

    def log_message(self, fmt, *args):   # 日志不带链接
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0][:40]))

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        key = load_key()
        got = self.headers.get("Authorization", "")
        return bool(key) and hmac.compare_digest(got.encode("utf-8", "replace"), f"Bearer {key}".encode("utf-8"))

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"status": "ok"})
        if not self._authed():
            return self._send(401, {"error": "密钥不对"})
        m = re.fullmatch(r"/jobs/([0-9a-f]{32})", self.path)
        if not m:
            return self._send(404, {"error": "没有这个接口"})
        sweep()
        with LOCK:
            j = JOBS.get(m.group(1))
            snap = dict(j) if j else None
        if not snap:
            return self._send(404, {"error": "没有这个任务"})
        snap.pop("at", None)
        self._send(200, snap)

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "密钥不对"})
        if self.path != "/download":
            return self._send(404, {"error": "没有这个接口"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(min(n, 10_000)) or b"{}")
        except (ValueError, OSError):
            return self._send(400, {"error": "请求不对"})
        url = data.get("url") if isinstance(data, dict) else None
        mx = data.get("max_bytes") if isinstance(data, dict) else None
        if not isinstance(url, str) or not tweet_id(url):
            return self._send(400, {"error": "只收 x.com 或 twitter.com 的推文链接"})
        if not isinstance(mx, int) or isinstance(mx, bool) or mx <= 0:
            return self._send(400, {"error": "max_bytes 要写正整数"})
        mx = min(mx, MAX_BYTES_CEILING)
        job_id = uuid.uuid4().hex
        with LOCK:
            JOBS[job_id] = {"status": "running", "at": time.time()}
        threading.Thread(target=run_job, args=(job_id, url, mx), daemon=True).start()
        self._send(202, {"id": job_id})


def main() -> None:
    os.makedirs(DOWNLOADS, exist_ok=True)
    if not load_key():
        sys.exit("没有密钥：先运行 install.sh")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
