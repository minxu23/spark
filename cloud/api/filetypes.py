"""下载文件的 Content-Type（public 和 private 的 GET /file 共用）。

只放行三类：.md（text/markdown）、png、jpg、jpeg、gif、webp 图片，和 .pdf（application/pdf，一定加 attachment：
不让浏览器在站内直接打开，论文原件只用来下载）。
其余一律 application/octet-stream 加 Content-Disposition: attachment，不让浏览器当网页、脚本、SVG 打开
（公共库的内容来自订阅源，.html、.svg、.js 里可能有脚本）。
"""

from __future__ import annotations

MARKDOWN = "text/markdown; charset=utf-8"
OCTET = "application/octet-stream"
PDF = "application/pdf"
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
          ".webp": "image/webp"}


def download_type(name: str) -> tuple[str, bool]:
    """返回 (Content-Type, 是否要加 attachment)。"""
    lower = name.lower()
    if lower.endswith(".md"):
        return MARKDOWN, False
    dot = lower.rfind(".")
    if dot >= 0 and lower[dot:] in IMAGES:
        return IMAGES[lower[dot:]], False
    if lower.endswith(".pdf"):
        return PDF, True
    return OCTET, True


def apply(resp, name: str) -> None:
    mimetype, attachment = download_type(name)
    resp.headers["Content-Type"] = mimetype
    if attachment:
        resp.headers["Content-Disposition"] = "attachment"


def magic_ok(name: str, data: bytes) -> bool:
    """图片的文件头跟扩展名对得上（docs/云端规格/v0.4-私有区上传和回收区.md 1.1 节）：png、jpg/jpeg、gif、webp。别的扩展名一律不对。
    广场剪藏的图片（cloud/public/square_clips）用它；SVG 不收。"""
    lower = name.lower()
    dot = lower.rfind(".")
    ext = lower[dot:] if dot >= 0 else ""
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


MAGIC_HEAD_BYTES = 12   # 判断文件头最多看前几个字节（webp 要 12 个）


def upload_magic_ok(name: str, data: bytes) -> bool:
    """私有区上传（v0.4 第 2 批）：图片同 magic_ok，另收 .pdf（以 %PDF- 开头）。data 只要前 MAGIC_HEAD_BYTES 个字节。
    广场剪藏不用它：剪藏只收图片。"""
    if name.lower().endswith(".pdf"):
        return data.startswith(b"%PDF-")
    return magic_ok(name, data)
