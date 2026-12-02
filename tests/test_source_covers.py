"""来源封面服务与接口测试（第 3a 批）。

所有测试均使用假的网络层或本机回环临时 HTTPServer，不连外网；
所有缓存均写入临时 SPARK_HOME，不碰 ~/.spark，不写笔记库。
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import struct
import threading
import time

import pytest

from core import subscriptions_store, vault
from core.api_v1 import app as api_app
from core.services import covers as covers_service
from core.services import sources as sources_service

H = {"Host": "127.0.0.1:8760"}
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
    b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _png(w: int, h: int) -> bytes:
    """只有文件头的 PNG：尺寸检查只读 IHDR。"""
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00fake"


def _jpeg(w: int, h: int) -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x04ab" + b"\xff\xc0\x00\x11\x08" + struct.pack(">HH", h, w) + b"\x03fake"


PNG_COVER = _png(400, 400)
JPEG_COVER = _jpeg(600, 600)


def _fake_fetcher(routes: dict[str, covers_service.FetchResponse | Exception]):
    calls: list[dict] = []

    def _fetch(url: str, *, timeout=10, max_bytes=2 * 1024 * 1024, expect_image=False):
        calls.append({"url": url, "timeout": timeout, "max_bytes": max_bytes, "expect_image": expect_image})
        if url not in routes:
            raise covers_service.CoverFetchError(f"未模拟的链接：{url}")
        val = routes[url]
        if isinstance(val, Exception):
            raise val
        return val

    return _fetch, calls


# ---------------------------------------------------------------- 四种来源发现与缓存


def test_来源封面_ApplePodcasts取artworkUrl600(tmp_path):
    spark_home = str(tmp_path / "home")
    lookup_url = "https://itunes.apple.com/lookup?id=1234567890&entity=podcast"
    img_url = "https://is1-ssl.mzstatic.com/image/thumb/cover600x600.jpg"
    fetcher, calls = _fake_fetcher({
        lookup_url: covers_service.FetchResponse(
            url=lookup_url,
            status=200,
            content_type="application/json",
            body=json.dumps({"resultCount": 1, "results": [{"artworkUrl600": img_url}]}).encode("utf-8"),
        ),
        img_url: covers_service.FetchResponse(
            url=img_url,
            status=200,
            content_type="image/jpeg",
            body=JPEG_COVER,
        ),
    })

    ok, err = covers_service.fetch_and_cache_one(
        "播客/Apple节目",
        "https://podcasts.apple.com/us/podcast/demo/id1234567890",
        kind="podcast",
        spark_home=spark_home,
        fetcher=fetcher,
        now=1000.0,
    )
    assert ok is True and err == ""
    hit = covers_service.get_cover("播客/Apple节目", spark_home=spark_home)
    assert hit is not None
    path, ct = hit
    assert ct == "image/jpeg"
    assert path.startswith(os.path.realpath(os.path.join(spark_home, "cache", "covers")))
    assert open(path, "rb").read() == JPEG_COVER
    assert calls[0]["url"] == lookup_url
    assert calls[1]["url"] == img_url and calls[1]["expect_image"] is True


def test_来源封面_播客RSS优先itunes_image其次image_url(tmp_path):
    spark_home = str(tmp_path / "home")
    rss_itunes = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
      <channel>
        <title>Pod A</title>
        <itunes:image href="https://cdn.example.com/itunes.png"/>
        <image><url>https://cdn.example.com/fallback.png</url></image>
      </channel>
    </rss>""".encode("utf-8")
    rss_fallback = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Pod B</title>
        <image><url>/art/channel.png</url></image>
      </channel>
    </rss>""".encode("utf-8")

    fetcher, _ = _fake_fetcher({
        "https://pod.example.com/a/feed.xml": covers_service.FetchResponse(
            "https://pod.example.com/a/feed.xml", 200, "application/rss+xml", rss_itunes
        ),
        "https://cdn.example.com/itunes.png": covers_service.FetchResponse(
            "https://cdn.example.com/itunes.png", 200, "image/png", PNG_COVER
        ),
        "https://pod.example.com/b/rss.xml": covers_service.FetchResponse(
            "https://pod.example.com/b/rss.xml", 200, "application/rss+xml", rss_fallback
        ),
        "https://pod.example.com/art/channel.png": covers_service.FetchResponse(
            "https://pod.example.com/art/channel.png", 200, "image/png", PNG_COVER
        ),
    })

    ok1, _ = covers_service.fetch_and_cache_one(
        "播客/PodA", "https://pod.example.com/a/feed.xml", kind="podcast", source_type="rss",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    ok2, _ = covers_service.fetch_and_cache_one(
        "播客/PodB", "https://pod.example.com/b/rss.xml", kind="podcast", source_type="rss",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok1 is True and ok2 is True
    idx = json.loads(open(covers_service.index_path(spark_home), encoding="utf-8").read())
    assert idx["items"]["播客/PodA"]["image_url"] == "https://cdn.example.com/itunes.png"
    assert idx["items"]["播客/PodB"]["image_url"] == "https://pod.example.com/art/channel.png"


def test_来源封面_YouTube频道取og_image(tmp_path):
    spark_home = str(tmp_path / "home")
    yt_url = "https://www.youtube.com/@demo-channel"
    avatar = "https://yt3.googleusercontent.com/avatar=s900.jpg"
    html = f'<html><head><meta property="og:image" content="{avatar}"></head></html>'.encode("utf-8")
    fetcher, _ = _fake_fetcher({
        yt_url: covers_service.FetchResponse(yt_url, 200, "text/html", html),
        avatar: covers_service.FetchResponse(avatar, 200, "image/jpeg", JPEG_COVER),
    })
    ok, err = covers_service.fetch_and_cache_one(
        "播客/YT频道", yt_url, kind="podcast", source_type="youtube",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok is True and err == ""
    assert covers_service.has_cover("播客/YT频道", spark_home=spark_home) is True


def test_来源封面_网站优先apple_touch_icon其次og_image_不用favicon(tmp_path):
    spark_home = str(tmp_path / "home")
    html_touch = b"""<html><head>
      <link rel="icon" href="/favicon.ico">
      <link rel="apple-touch-icon" sizes="120x120" href="/touch-120.png">
      <link rel="apple-touch-icon" sizes="180x180" href="/touch-180.png">
      <meta property="og:image" content="https://site-a.example.com/og.png">
    </head></html>"""
    html_og = b"""<html><head>
      <link rel="shortcut icon" href="/favicon.ico">
      <meta property="og:image" content="/social.png">
    </head></html>"""
    html_favicon_only = b"""<html><head>
      <link rel="icon" sizes="16x16" href="/favicon.ico">
    </head></html>"""

    fetcher, _ = _fake_fetcher({
        "https://site-a.example.com/": covers_service.FetchResponse("https://site-a.example.com/", 200, "text/html", html_touch),
        "https://site-a.example.com/touch-180.png": covers_service.FetchResponse("https://site-a.example.com/touch-180.png", 200, "image/png", PNG_COVER),
        "https://site-b.example.com/": covers_service.FetchResponse("https://site-b.example.com/", 200, "text/html", html_og),
        "https://site-b.example.com/social.png": covers_service.FetchResponse("https://site-b.example.com/social.png", 200, "image/png", PNG_COVER),
        "https://site-c.example.com/": covers_service.FetchResponse("https://site-c.example.com/", 200, "text/html", html_favicon_only),
    })

    # 信息订阅 URL 是 /feed/，应取首页 apple-touch-icon（最大尺寸 180x180）
    ok_a, _ = covers_service.fetch_and_cache_one(
        "信息/站点A", "https://site-a.example.com/feed/", kind="track", source_type="rss",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    ok_b, _ = covers_service.fetch_and_cache_one(
        "信息/站点B", "https://site-b.example.com/news", kind="track", source_type="article",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    ok_c, err_c = covers_service.fetch_and_cache_one(
        "信息/站点C", "https://site-c.example.com/feed/", kind="track", source_type="rss",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok_a is True and ok_b is True
    assert ok_c is False and "未找到封面地址" in err_c
    assert covers_service.has_cover("信息/站点C", spark_home=spark_home) is False

    idx = json.loads(open(covers_service.index_path(spark_home), encoding="utf-8").read())
    assert idx["items"]["信息/站点A"]["image_url"] == "https://site-a.example.com/touch-180.png"
    assert idx["items"]["信息/站点B"]["image_url"] == "https://site-b.example.com/social.png"


def test_来源封面_会议不取封面(tmp_path):
    spark_home = str(tmp_path / "home")
    fetcher, calls = _fake_fetcher({})
    summary = covers_service.refresh_covers(
        [{"rel": "会议/GTC 2026", "url": "https://example.com/gtc", "kind": "summit"}],
        spark_home=spark_home,
        fetcher=fetcher,
        now=1000.0,
    )
    assert summary["attempted"] == 0 and summary["skipped"] == 1
    assert calls == []


# ---------------------------------------------------------------- 外发规则（真实 default_fetch + 本机回环）


@pytest.fixture
def local_http(monkeypatch):
    """本机 127.0.0.1 临时 HTTPServer，只用于测试 default_fetch 的外发规则，不连外网。"""
    monkeypatch.setattr(covers_service, "ALLOW_PRIVATE_HOSTS", True)
    recorded_headers: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_GET(self):
            recorded_headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.path == "/ok.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png; charset=binary")
                self.send_header("Content-Length", str(len(PNG_1X1)))
                self.end_headers()
                self.wfile.write(PNG_1X1)
            elif self.path == "/not-image":
                body = b"<html>not an image</html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/too-big-header":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(covers_service.MAX_IMAGE_BYTES + 1))
                self.end_headers()
            elif self.path == "/too-big-stream":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                chunk = b"\x00" * 65536
                for _ in range(34):  # > 2 MB
                    try:
                        self.wfile.write(chunk)
                    except BrokenPipeError:
                        break
            elif self.path == "/redirect-http":
                self.send_response(302)
                self.send_header("Location", "/ok.png")
                self.end_headers()
            elif self.path == "/redirect-file":
                self.send_response(302)
                self.send_header("Location", "file:///etc/passwd")
                self.end_headers()
            elif self.path == "/redirect-ftp":
                self.send_response(302)
                self.send_header("Location", "ftp://example.com/a.png")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", recorded_headers
    finally:
        srv.shutdown()
        srv.server_close()


def test_外发规则_UA固定Spark1_0_不带身份信息(local_http):
    base, headers = local_http
    resp = covers_service.default_fetch(f"{base}/ok.png", expect_image=True)
    assert resp.content_type == "image/png"
    assert resp.body == PNG_1X1
    assert headers[-1].get("user-agent") == "Spark/1.0"
    assert "cookie" not in headers[-1]
    assert "authorization" not in headers[-1]


def test_外发规则_拒绝非图片_超2MB_非http跳转(local_http):
    base, _ = local_http
    # 非 image/*
    with pytest.raises(covers_service.CoverFetchError, match="不是图片"):
        covers_service.default_fetch(f"{base}/not-image", expect_image=True)
    # Content-Length > 2 MB
    with pytest.raises(covers_service.CoverFetchError, match="超过大小上限"):
        covers_service.default_fetch(f"{base}/too-big-header", max_bytes=covers_service.MAX_IMAGE_BYTES, expect_image=True)
    # 流式无 Content-Length > 2 MB
    with pytest.raises(covers_service.CoverFetchError, match="超过大小上限"):
        covers_service.default_fetch(f"{base}/too-big-stream", max_bytes=covers_service.MAX_IMAGE_BYTES, expect_image=True)
    # 跳转到 file:// 和 ftp://
    with pytest.raises(covers_service.CoverFetchError, match="非 http/https"):
        covers_service.default_fetch(f"{base}/redirect-file", expect_image=True)
    with pytest.raises(covers_service.CoverFetchError, match="非 http/https"):
        covers_service.default_fetch(f"{base}/redirect-ftp", expect_image=True)
    # 合法 http 跳转放行
    resp = covers_service.default_fetch(f"{base}/redirect-http", expect_image=True)
    assert resp.body == PNG_1X1 and resp.url == f"{base}/ok.png"
    # 初始非 http/https 协议拒绝
    with pytest.raises(covers_service.CoverFetchError, match="不支持的链接协议"):
        covers_service.default_fetch("file:///etc/passwd", expect_image=True)


# ---------------------------------------------------------------- 限流、刷新与冷却


def test_每轮最多20个_失败7天内不重试_成功30天后刷新(tmp_path):
    spark_home = str(tmp_path / "home")
    routes: dict[str, covers_service.FetchResponse | Exception] = {}
    targets = []
    for i in range(25):
        home = f"https://s{i}.example.com/"
        img = f"https://s{i}.example.com/touch.png"
        targets.append({"rel": f"信息/源{i}", "url": f"{home}feed/", "kind": "track", "source_type": "rss"})
        if i == 0:
            routes[home] = covers_service.CoverFetchError("HTTP 503")
        else:
            routes[home] = covers_service.FetchResponse(
                home, 200, "text/html", b'<link rel="apple-touch-icon" href="/touch.png">'
            )
            routes[img] = covers_service.FetchResponse(img, 200, "image/png", PNG_COVER)

    fetcher, calls = _fake_fetcher(routes)
    t0 = 1_700_000_000.0

    # 第 1 轮：最多 20 个（1 失败 + 19 成功）
    r1 = covers_service.refresh_covers(targets, spark_home=spark_home, fetcher=fetcher, now=t0)
    assert r1["attempted"] == 20
    assert r1["succeeded"] == 19
    assert r1["failed"] == 1
    assert r1["failures"][0]["rel"] == "信息/源0"

    # 第 2 轮（1 天后）：前 19 个成功未满 30 天跳过，源0 失败未满 7 天跳过，只拉剩下的 5 个
    calls.clear()
    r2 = covers_service.refresh_covers(targets, spark_home=spark_home, fetcher=fetcher, now=t0 + 86400)
    assert r2["attempted"] == 5
    assert r2["succeeded"] == 5
    assert not any("s0.example.com" in c["url"] for c in calls)

    # 7 天后：源0 解除冷却，允许重试；其余 24 个未满 30 天跳过
    routes["https://s0.example.com/"] = covers_service.FetchResponse(
        "https://s0.example.com/", 200, "text/html", b'<link rel="apple-touch-icon" href="/touch.png">'
    )
    routes["https://s0.example.com/touch.png"] = covers_service.FetchResponse(
        "https://s0.example.com/touch.png", 200, "image/png", PNG_COVER
    )
    calls.clear()
    r3 = covers_service.refresh_covers(
        targets, spark_home=spark_home, fetcher=fetcher, now=t0 + covers_service.FAILURE_COOLDOWN_SECONDS + 1
    )
    assert r3["attempted"] == 1 and r3["succeeded"] == 1
    assert covers_service.has_cover("信息/源0", spark_home=spark_home) is True

    # 31 天后：已缓存的条目到期刷新（仍受每轮 20 个上限约束）
    calls.clear()
    r4 = covers_service.refresh_covers(
        targets, spark_home=spark_home, fetcher=fetcher, now=t0 + covers_service.REFRESH_INTERVAL_SECONDS + 86400 * 2
    )
    assert r4["attempted"] == 20 and r4["succeeded"] == 20


# ---------------------------------------------------------------- /api/v1/sources 与 /api/v1/sources/cover


@pytest.fixture
def vault_dir(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    v.mkdir()
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(vault, "vault_root", lambda: str(v))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "spark-home"))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subs.json"))
    return v


@pytest.fixture
def local(vault_dir):
    return api_app.create_app(api_app.LOCAL).test_client()


def test_接口_sources带cover字段_cover接口返回原图带CacheControl_404与路径校验(local, vault_dir, tmp_path):
    pod = vault_dir / "Spark" / "播客" / "节目甲"
    (pod / "notes").mkdir(parents=True)
    (pod / "notes" / "001.md").write_text("# 第一期\n", encoding="utf-8")
    (pod / ".manifest.json").write_text(
        json.dumps({"content_type": "series", "entries": {"e1": {"ok": True, "note_relative_path": "notes/001.md"}}}),
        encoding="utf-8",
    )
    sub = subscriptions_store.add(
        url="https://pod.example.com/feed.xml", name="节目甲", category="测试",
        output_dir=str(vault_dir), source_type="rss", kind="podcast",
    )
    subscriptions_store.update(sub["id"], {"folder": str(pod)})

    # 缓存前：/api/v1/sources 立即可用，cover 为 False；/sources/cover 返回 404
    r_before = local.get("/sources", headers=H)
    assert r_before.status_code == 200
    items = r_before.get_json()["sources"]
    assert len(items) == 1 and items[0]["rel"] == "播客/节目甲" and items[0]["cover"] is False
    assert r_before.headers.get("Cache-Control") == "no-store"

    r_404 = local.get("/sources/cover", query_string={"rel": "播客/节目甲"}, headers=H)
    assert r_404.status_code == 404
    assert r_404.get_json()["error"]["code"] == "cover_not_found"

    # 假网络层补封面（只写 SPARK_HOME/cache/covers/，不写笔记库）
    vault_before = sorted(str(p) for p in vault_dir.rglob("*"))
    rss = b'<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><itunes:image href="https://cdn.example.com/c.png"/></channel></rss>'
    fetcher, _ = _fake_fetcher({
        "https://pod.example.com/feed.xml": covers_service.FetchResponse("https://pod.example.com/feed.xml", 200, "application/rss+xml", rss),
        "https://cdn.example.com/c.png": covers_service.FetchResponse("https://cdn.example.com/c.png", 200, "image/png", PNG_COVER),
    })
    summary = covers_service.refresh_vault_covers(str(vault_dir), fetcher=fetcher, now=1000.0)
    assert summary["succeeded"] == 1
    assert sorted(str(p) for p in vault_dir.rglob("*")) == vault_before  # 笔记库一字未改

    # 缓存后：cover 为 True；/sources/cover 返回 200 + 原图 + Cache-Control
    r_after = local.get("/sources", headers=H)
    assert r_after.get_json()["sources"][0]["cover"] is True

    r_img = local.get("/sources/cover", query_string={"rel": "播客/节目甲"}, headers=H)
    assert r_img.status_code == 200
    assert r_img.data == PNG_COVER
    assert r_img.mimetype == "image/png"
    assert "max-age=" in (r_img.headers.get("Cache-Control") or "")

    # 路径校验：越界、绝对路径、空、点段、指向库外符号链接一律 400 bad_path
    for bad in ("", "../etc/passwd", "播客/../../etc", "/etc/passwd", "C:/x", "~/x", "播客\\a", ".hidden/a", "a//b"):
        rb = local.get("/sources/cover", query_string={"rel": bad}, headers=H)
        assert rb.status_code == 400, bad
        assert rb.get_json()["error"]["code"] == "bad_path", bad

    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, vault_dir / "Spark" / "badlink")
    r_sym = local.get("/sources/cover", query_string={"rel": "badlink/x"}, headers=H)
    assert r_sym.status_code == 400
    assert r_sym.get_json()["error"]["code"] == "bad_path"


def test_后台补封面不阻塞启动_sources立即可用(local, vault_dir, monkeypatch):
    gate = threading.Event()
    started = threading.Event()

    def _slow_refresh(vault_root=None, **kwargs):
        started.set()
        gate.wait(timeout=5)
        return {"attempted": 0, "succeeded": 0, "failed": 0, "skipped": 0, "failures": []}

    monkeypatch.setattr(covers_service, "refresh_vault_covers", _slow_refresh)
    assert covers_service.start_background_refresh(str(vault_dir)) is True
    assert started.wait(timeout=2) is True
    # 后台仍在等待时，/api/v1/sources 立即返回 200
    r = local.get("/sources", headers=H)
    assert r.status_code == 200
    assert r.get_json() == {"sources": []}
    gate.set()
    covers_service.stop_background_refresh()
    _wait_bg_idle()


def _wait_bg_idle(timeout: float = 3.0) -> None:
    end = time.time() + timeout
    while covers_service._BG_RUNNING and time.time() < end:
        time.sleep(0.01)
    assert covers_service._BG_RUNNING is False


# ---------------------------------------------------------------- 第 1 次修改补的测试


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8760/api/apps",
    "http://localhost/x.png",
    "http://192.168.1.10/x.png",
    "http://10.0.0.2/x.png",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]/x.png",
])
def test_外发规则_拒绝回环和局域网地址(url):
    assert covers_service.ALLOW_PRIVATE_HOSTS is False
    with pytest.raises(covers_service.CoverFetchError, match="非公网"):
        covers_service.default_fetch(url, expect_image=True)


def test_外发规则_跳转到局域网地址也拒绝():
    import urllib.request

    handler = covers_service._SafeRedirectHandler()
    req = urllib.request.Request("https://cdn.example.com/a.png")
    with pytest.raises(covers_service.CoverFetchError, match="非公网"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8760/api/apps")


def test_图片尺寸_认得出四种格式():
    assert covers_service.image_size(_png(300, 200)) == (300, 200)
    assert covers_service.image_size(_jpeg(640, 480)) == (640, 480)
    assert covers_service.image_size(b"GIF89a" + struct.pack("<HH", 150, 160) + b"x") == (150, 160)
    vp8x = b"RIFF\x00\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00\x00\x00\x00\x00" + (899).to_bytes(3, "little") + (899).to_bytes(3, "little")
    assert covers_service.image_size(vp8x) == (900, 900)
    assert covers_service.image_size(b"not an image at all") is None


@pytest.mark.parametrize("ct,body,reason", [
    ("image/png", PNG_1X1, "太小"),
    ("image/png", _png(1200, 630), "正方形"),
    ("image/x-icon", b"\x00\x00\x01\x00" + b"x" * 40, "不收"),
    ("image/svg+xml", b"<svg/>", "不收"),
    ("image/png", b"\x89PNG broken", "认不出"),
])
def test_图片尺寸_小图标_横幅_ico_svg都不收(ct, body, reason):
    with pytest.raises(covers_service.CoverFetchError, match=reason):
        covers_service.check_cover_image(ct, body)


def test_网站_第一张不合格时换下一个候选(tmp_path):
    spark_home = str(tmp_path / "home")
    html = b"""<html><head>
      <link rel="apple-touch-icon" href="/fav.ico">
      <meta property="og:image" content="/banner.png">
      <meta property="og:image" content="/square.png">
    </head></html>"""
    fetcher, _ = _fake_fetcher({
        "https://site.example.com/": covers_service.FetchResponse("https://site.example.com/", 200, "text/html", html),
        "https://site.example.com/fav.ico": covers_service.FetchResponse("https://site.example.com/fav.ico", 200, "image/vnd.microsoft.icon", b"\x00\x00\x01\x00" + b"x" * 40),
        "https://site.example.com/banner.png": covers_service.FetchResponse("https://site.example.com/banner.png", 200, "image/png", _png(1200, 630)),
        "https://site.example.com/square.png": covers_service.FetchResponse("https://site.example.com/square.png", 200, "image/png", PNG_COVER),
    })
    ok, err = covers_service.fetch_and_cache_one(
        "信息/站点", "https://site.example.com/news", kind="track", source_type="article",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok is True, err
    idx = json.loads(open(covers_service.index_path(spark_home), encoding="utf-8").read())
    assert idx["items"]["信息/站点"]["image_url"] == "https://site.example.com/square.png"


def test_网站_候选都不合格就记失败_不存小图(tmp_path):
    spark_home = str(tmp_path / "home")
    html = b'<link rel="apple-touch-icon" href="/tiny.png">'
    fetcher, _ = _fake_fetcher({
        "https://tiny.example.com/": covers_service.FetchResponse("https://tiny.example.com/", 200, "text/html", html),
        "https://tiny.example.com/tiny.png": covers_service.FetchResponse("https://tiny.example.com/tiny.png", 200, "image/png", PNG_1X1),
    })
    ok, err = covers_service.fetch_and_cache_one(
        "信息/小图", "https://tiny.example.com/", kind="track", source_type="article",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok is False and "太小" in err
    assert covers_service.has_cover("信息/小图", spark_home=spark_home) is False


def test_信息RSS_先取频道图再看首页(tmp_path):
    spark_home = str(tmp_path / "home")
    feed = b'<rss version="2.0"><channel><image><url>https://cdn.example.com/logo.png</url></image></channel></rss>'
    fetcher, calls = _fake_fetcher({
        "https://news.example.com/feed/": covers_service.FetchResponse("https://news.example.com/feed/", 200, "application/rss+xml", feed),
        "https://news.example.com/": covers_service.FetchResponse("https://news.example.com/", 200, "text/html", b"<html></html>"),
        "https://cdn.example.com/logo.png": covers_service.FetchResponse("https://cdn.example.com/logo.png", 200, "image/png", PNG_COVER),
    })
    ok, err = covers_service.fetch_and_cache_one(
        "信息/新闻", "https://news.example.com/feed/", kind="track", source_type="rss",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok is True, err
    assert calls[0]["url"] == "https://news.example.com/feed/"


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/playlist?list=PLabc123",
    "https://www.youtube.com/watch?v=vid1&list=PLabc123&index=3",
])
def test_YouTube播放列表_取所属频道头像_不用视频截图(tmp_path, url):
    spark_home = str(tmp_path / "home")
    channel_id = "UC" + "a" * 22
    playlist_html = (
        '<meta property="og:image" content="https://i.ytimg.com/vi/vid1/hqdefault.jpg">'
        f'<script>var ytInitialData={{"owner":{{"browseId":"{channel_id}"}}}}</script>'
    ).encode("utf-8")
    channel_url = f"https://www.youtube.com/channel/{channel_id}"
    avatar = "https://yt3.googleusercontent.com/av=s900"
    fetcher, calls = _fake_fetcher({
        "https://www.youtube.com/playlist?list=PLabc123": covers_service.FetchResponse("https://www.youtube.com/playlist?list=PLabc123", 200, "text/html", playlist_html),
        channel_url: covers_service.FetchResponse(channel_url, 200, "text/html", f'<meta property="og:image" content="{avatar}">'.encode("utf-8")),
        avatar: covers_service.FetchResponse(avatar, 200, "image/jpeg", JPEG_COVER),
    })
    ok, err = covers_service.fetch_and_cache_one(
        "播客/列表", url, kind="podcast", source_type="youtube",
        spark_home=spark_home, fetcher=fetcher, now=1000.0,
    )
    assert ok is True, err
    assert [c["url"] for c in calls] == ["https://www.youtube.com/playlist?list=PLabc123", channel_url, avatar]
    assert not any("i.ytimg.com" in c["url"] for c in calls)


def test_播客排在信息前面补(monkeypatch):
    # 来源清单里信息在前、播客在后，补封面时要先补播客
    monkeypatch.setattr(sources_service, "list_sources", lambda root: [
        {"rel": "信息/甲站", "kind": "track"},
        {"rel": "播客/乙台", "kind": "series"},
    ])
    monkeypatch.setattr(sources_service, "_subscriptions_by_folder", lambda root: {
        "Spark/信息/甲站": {"url": "https://a.example.com/feed/", "kind": "track", "source_type": "rss"},
        "Spark/播客/乙台": {"url": "https://www.youtube.com/@b", "kind": "podcast", "source_type": "youtube"},
    })
    targets = covers_service._vault_cover_targets("/unused")
    assert [t["rel"] for t in targets] == ["播客/乙台", "信息/甲站"]


def test_后台定期补_还有没补的就再跑一轮(vault_dir, monkeypatch):
    rounds: list[float] = []
    two = threading.Event()

    def _refresh(vault_root=None, **kwargs):
        rounds.append(time.time())
        if len(rounds) >= 2:
            two.set()
        return {"attempted": 20, "succeeded": 20, "failed": 0, "skipped": 0, "failures": [], "more": len(rounds) < 2}

    monkeypatch.setattr(covers_service, "refresh_vault_covers", _refresh)
    monkeypatch.setattr(covers_service, "ROUND_GAP_SECONDS", 0.05)
    monkeypatch.setattr(covers_service, "IDLE_GAP_SECONDS", 60)
    assert covers_service.start_background_refresh(str(vault_dir)) is True
    try:
        assert two.wait(timeout=3) is True
        time.sleep(0.2)
        assert len(rounds) == 2  # 第 2 轮没有剩下的，进入 6 小时的空闲等待
    finally:
        covers_service.stop_background_refresh()
        _wait_bg_idle()



def test_外发规则_慢速服务器超过总时长就停(monkeypatch):
    import io

    class SlowResp(io.BytesIO):
        status = 200
        headers = {"Content-Type": "image/png"}

        def geturl(self):
            return "https://slow.example.com/a.png"

        def read(self, n=-1):
            return b"x" * 10

    class Opener:
        def open(self, req, timeout=None):
            return SlowResp()

    clock = iter([0.0, 0.0, 10.0, 20.0, 40.0, 50.0])
    monkeypatch.setattr(covers_service, "_check_public_host", lambda host: None)
    monkeypatch.setattr(covers_service.urllib.request, "build_opener", lambda *a: Opener())
    monkeypatch.setattr(covers_service.time, "monotonic", lambda: next(clock))
    with pytest.raises(covers_service.CoverFetchError, match="总时长"):
        covers_service.default_fetch("https://slow.example.com/a.png", expect_image=True)
