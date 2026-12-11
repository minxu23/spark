#!/usr/bin/env python3
"""本机云端环境的造数据脚本（local-dev.sh 在 start 第一次建库时调它）。用法：local-dev-seed.py <数据根目录> <域名> <账号文件>

造：一个管理员、一个普通用户（密码随机，只写进账号文件，权限 0600，不打印）；
一个公共订阅（不自动检查，不联网）；三篇带配图的广场文章（相对路径图片，W1）；
一个私人文件夹（含带图的笔记）；三个回收区文件（W3）。
走真实的接口（Flask 测试客户端，不开端口），所以数据跟真用户做出来的一样。不联网，不填任何模型钥匙。
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import secrets
import struct
import sys
import zlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import service  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.public import library  # noqa: E402
from cloud.public import subscriptions as public_subs  # noqa: E402

ADMIN = "admin@local.test"
USER = "reader@local.test"
NICK = "本机读者"


def png(rgb: tuple, size: int = 64) -> bytes:
    """一张纯色 PNG（标准库做，不依赖图片库）。"""
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def clip(title: str, url: str, images: list[str], when: str) -> str:
    refs = "".join(f"\n![配图 {n}](attachments/{n})\n" for n in images)
    return (f"---\ntitle: \"{title}\"\nsource: \"本机例子网\"\nurl: \"{url}\"\npublished: 2026-11-19\n---\n\n"
            f"# {title}\n\n- 来源：本机例子网\n- 发布时间：{when}\n\n## 正文\n\n这是一篇本机造出来的文章，用来看配图和时间。\n"
            f"{refs}\n[阅读原文]({url})\n")


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    data_root, domain, account_file = argv[1], argv[2], argv[3]
    pw = {"admin": secrets.token_urlsafe(12), "user": secrets.token_urlsafe(12)}
    conn = db.open_db(data_root)
    service.create_account(conn, ADMIN, pw["admin"], role="admin")
    service.create_account(conn, USER, pw["user"])
    conn.close()
    fd = os.open(account_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"管理员  {ADMIN}  {pw['admin']}\n普通用户  {USER}  {pw['user']}\n")

    lib = library.locate(data_root)
    library.ensure(lib)
    sub = public_subs.add(lib, url="https://feeds.example.com/local-demo.xml", name="本机演示播客",
                          kind="podcast", source_type="rss")
    public_subs.set_auto_check(lib, sub["id"], False)

    app = api_app.create_app(data_root, domain)
    client = app.test_client()
    headers = {"Host": domain}
    env = {"REMOTE_ADDR": "127.0.0.1"}

    def call(method, path, token=None, **kw):
        h = dict(headers)
        if token:
            h["Authorization"] = f"Bearer {token}"
        h.update(kw.pop("headers", {}))
        return client.open(path, method=method, headers=h, environ_base=env, **kw)

    r = call("POST", "/api/v1/auth/login", json={"email": USER, "password": pw["user"]})
    assert r.status_code == 200, r.status_code
    token = r.get_json()["token"]
    assert call("PUT", "/api/v1/account/nickname", token, json={"nickname": NICK}).status_code == 200

    colors = [(214, 96, 77), (67, 147, 195), (120, 180, 90), (230, 190, 60)]
    articles = [("本机文章一：两张配图", "https://news.example.com/local-1", ["a.png", "b.png"], "2026年11月19日，21:12（UTC+8）"),
                ("本机文章二：一张配图", "https://news.example.com/local-2", ["c.png"], "2026年11月20日，08:05（UTC+0）"),
                ("本机文章三：没有配图", "https://news.example.com/local-3", [], "2026年11月21日，23:30（UTC-8）")]
    for n, (title, url, names, when) in enumerate(articles):
        raw = [png(colors[(n + i) % len(colors)], 64 + 8 * (n + i)) for i in range(len(names))]
        names = [hashlib.sha256(b).hexdigest()[:16] + ".png" for b in raw]      # 接口要求：16 位十六进制 + 扩展名
        files = dict(zip(names, raw))
        meta = [{"name": k, "sha256": hashlib.sha256(v).hexdigest(), "size": len(v)} for k, v in files.items()]
        r = call("POST", "/api/v1/square/clips", token, json={"markdown": clip(title, url, names, when),
                                                              "note": "本机造的", "images": meta})
        assert r.status_code == 200, (r.status_code, r.get_data(as_text=True)[:200])
        made = r.get_json()
        for name in made["need"]:
            r = call("PUT", f"/api/v1/square/clips/{made['id']}/images/{name}", token, data=files[name])
            assert r.status_code == 200, r.status_code
        assert call("POST", f"/api/v1/square/clips/{made['id']}/publish", token).status_code == 200

    def put(path: str, body: bytes) -> str:
        r = call("PUT", "/api/v1/private/file", token, query_string={"path": path}, data=body,
                 headers={"If-None-Match": "*"})
        assert r.status_code == 201, (path, r.status_code, r.get_data(as_text=True)[:200])
        return r.get_json()["sha"]

    base = "Spark/笔记/项目甲"
    put(f"{base}/attachments/p.png", png((90, 90, 160)))
    put(f"{base}/带图的笔记.md", "# 带图的笔记\n\n- 修改时间：2026年11月19日，21:12（UTC+8）\n\n![私有配图](attachments/p.png)\n".encode())
    put(f"{base}/普通笔记.md", "# 普通笔记\n\n只有文字。\n".encode())
    put("Spark/笔记/项目乙/想法.md", "# 想法\n\n一条想法。\n".encode())
    gone = [(f"{base}/旧稿一.md", "旧稿一"), (f"{base}/旧稿二.md", "旧稿二"), ("Spark/笔记/项目乙/废弃.md", "废弃")]
    for path, title in gone:
        sha = put(path, f"# {title}\n\n要进回收区。\n".encode())
        r = call("DELETE", "/api/v1/private/file", token, query_string={"path": path}, headers={"If-Match": f'"{sha}"'})
        assert r.status_code == 200, (path, r.status_code, r.get_data(as_text=True)[:200])
    print("造数据完成：2 个账号、1 个公共订阅、3 篇广场文章、私人文件夹、3 个回收区文件")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
