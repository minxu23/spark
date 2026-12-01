"""笔记库里的图片和文件：文件名匹配、查图片引用、blob sha。
（从 core/remote_tasks.py 搬来，原处转出；cable_sync 的 blob_sha 也并到这里。）"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
from typing import Optional

from core import vault

MAX_PURGE_IMAGES = 300
_IMAGE_NAME_RE = re.compile(r"^[^/\\.][^/\\]*\.(?:jpg|jpeg|png|gif|webp)$", re.I)


class _Unreadable(Exception):
    pass


UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
# 查图片引用时读哪些文件：笔记库里的文本类文件（Markdown、白板、Bases、导出的网页、样式表……）
TEXT_EXTS = (".md", ".canvas", ".base", ".html", ".htm", ".excalidraw", ".css", ".json", ".txt", ".svg", ".xml",
             ".yaml", ".yml", ".csv")
JSON_EXTS = (".canvas", ".json", ".excalidraw")
# 白名单之外的文件：不是这些二进制类型、不超过 EXTRA_MAX_BYTES 的也查（.log 之类）；解不开的按字节找，读不了、太大的跳过
BINARY_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic", ".heif", ".avif", ".tif", ".tiff", ".ico",
               ".pdf", ".pptx", ".ppt", ".docx", ".doc", ".xlsx", ".xls", ".key", ".pages", ".numbers", ".epub",
               ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".dmg", ".pkg", ".app", ".exe", ".bin",
               ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".mp4", ".m4v", ".mov", ".avi", ".mkv",
               ".webm", ".ttf", ".otf", ".woff", ".woff2", ".sqlite", ".db", ".pyc", ".so", ".dylib", ".o", ".a",
               ".jar", ".class", ".psd", ".ai", ".sketch", ".fig")
EXTRA_MAX_BYTES = 2 * 1024 * 1024


def name_forms(n: str) -> set[str]:
    """文件名在文档里可能的写法：NFC 归一化、不分大小写，写成 %20、+ 的也算。"""
    import unicodedata
    n = unicodedata.normalize("NFC", n).lower()
    return {n, urllib.parse.quote(n).lower(), n.replace(" ", "+"), urllib.parse.quote(n, safe="").lower()}


def _raw_forms(n: str) -> set[bytes]:
    """不是 UTF-8 的文件按字节找：文件名的 UTF-8 字节，NFC、NFD 两种写法，ASCII 不分大小写。"""
    import unicodedata
    return {unicodedata.normalize(f, n).encode("utf-8").lower() for f in ("NFC", "NFD")}


class _Suffixes:
    """一批写法在一段文字（或字节）里出现了哪些。写法都以扩展名结尾：先找扩展名，再比它前面那一截，
    不用拿每个名字把整篇扫一遍（整个笔记库两亿多字、上千张图，挨个找要好几分钟）。结果跟逐个做包含检查一样。"""

    def __init__(self):
        self.anchors: dict = {}   # 扩展名 → {写法长度: {写法: {文件名}}}
        self.loose: list = []     # 没有点的写法：逐个找

    def add(self, form, name: str) -> None:
        dot = form.rfind("." if isinstance(form, str) else b".")
        if dot < 0:
            self.loose.append((form, name))
            return
        self.anchors.setdefault(form[dot:], {}).setdefault(len(form), {}).setdefault(form, set()).add(name)

    def find(self, hay) -> set[str]:
        out: set[str] = set()
        for tail, by_len in self.anchors.items():
            i = hay.find(tail)
            while i >= 0:
                end = i + len(tail)
                for size, table in by_len.items():
                    if end >= size:
                        hit = table.get(hay[end - size:end])
                        if hit:
                            out |= hit
                i = hay.find(tail, i + 1)
        out.update(n for form, n in self.loose if form in hay)
        return out


class NameMatcher:
    """一批文件名在一篇文档里出现了哪些（写法见 name_forms、_raw_forms）。"""

    def __init__(self, names):
        self.names = set(names)
        self.text, self.raw = _Suffixes(), _Suffixes()
        for n in self.names:
            for f in name_forms(n):
                self.text.add(f, n)
            for b in _raw_forms(n):
                self.raw.add(b, n)

    def in_text(self, text: str) -> set[str]:
        """text 要先做过 NFC 归一化、转成小写。"""
        return self.text.find(text)

    def in_bytes(self, data: bytes) -> set[str]:
        return self.raw.find(data.lower())   # 只动 ASCII 字母


def is_extra(name: str) -> bool:
    """白名单之外的文件（见 BINARY_EXTS 上面的说明）：读不了、太大就跳过，不算「读不出来的文档」。"""
    return not name.lower().endswith(TEXT_EXTS)


def doc_paths(root: str):
    """笔记库里要查的文档：(相对路径, 完整路径)。扩展名在 TEXT_EXTS 里的；别的不是二进制类型、不超过 2 MB 的也算
    （读不了就跳过，解不开按字节找）。跳过点开头的文件夹和文件（清理工具自己写的 output/.cleanup.json、.edits.json 都是点开头的）。"""
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for f in files:
            if f.startswith(".") or f.lower().endswith(BINARY_EXTS):
                continue
            full = os.path.join(d, f)
            if is_extra(f):
                try:
                    if os.path.islink(full) or os.path.getsize(full) > EXTRA_MAX_BYTES:
                        continue
                except OSError:
                    continue
            yield os.path.relpath(full, root).replace(os.sep, "/"), full


def file_stamp(full: str):
    """文件变没变的记号（修改时刻、大小、inode）：只用来决定要不要重读，重读之后按内容判断。"""
    st = os.stat(full)
    return [st.st_mtime_ns, st.st_size, st.st_ino]


def read_doc(full: str):
    """(文字, 原始字节)：带 BOM 的按 UTF-16 解，不然按 UTF-8 解，解不开的文字是 None。读不了抛 OSError。"""
    with open(full, "rb") as fh:
        data = fh.read()
    try:
        text = data.decode("utf-16") if data[:2] in UTF16_BOMS else data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    return text, data


def search_text(rel: str, text: str) -> str:
    """找文件名用的文字（NFC、小写）：原文；再加上 HTML 实体解开后的（&amp; 写的 a&b.jpg）；
    JSON 文件（.canvas、.excalidraw……）再加上解析出来的字符串（\\uXXXX 转义写的文件名）。任一处出现都算。"""
    import html as html_mod
    import unicodedata
    parts = [text]
    if "&" in text:
        un = html_mod.unescape(text)
        if un != text:
            parts.append(un)
    if rel.lower().endswith(JSON_EXTS) and "\\" in text:
        try:
            strings: list[str] = []

            def walk(x):
                if isinstance(x, str):
                    strings.append(x)
                elif isinstance(x, dict):
                    for k, val in x.items():
                        strings.append(k)
                        walk(val)
                elif isinstance(x, list):
                    for val in x:
                        walk(val)
            walk(json.loads(text))
            parts.append("\n".join(strings))
        except (ValueError, RecursionError):
            pass
    return unicodedata.normalize("NFC", "\n".join(parts)).lower()


def vault_docs(root: str, stats: Optional[dict] = None):
    """笔记库里要查的文档（见 doc_paths）。一篇给一个 (相对路径, 文字, 原始字节, 读不了的原因)：
    读不了的文字和字节是 None；带 BOM 的按 UTF-16 解，不然按 UTF-8 解，解不开的文字是 None（按字节找）。
    stats 给了就在读之前记下每篇的 file_stamp（清理工具动手前看哪些文档后来又变过）。"""
    for rel, full in doc_paths(root):
        extra = is_extra(rel)
        try:
            if stats is not None:
                stats[rel] = file_stamp(full)
            text, data = read_doc(full)
        except OSError as e:
            if not extra:
                yield rel, None, None, e
            continue
        if extra and len(data) > EXTRA_MAX_BYTES:   # 解不开的照样按字节找（同白名单里的文件）
            continue
        yield rel, text, data, None


def _image_referenced(root: str, names: set[str]) -> tuple[set[str], list[str]]:
    """整个笔记库（只跳过点开头的文件夹）哪些 Markdown、.canvas 里提到了这些图片。按文件名做纯文本包含检查：
    文件名和文档内容都先做 NFC 归一化、不分大小写，写成 %20、+ 的也算；不只认 ![](attachments/x.jpg) 这类引用写法：
    ![[x.jpg]]、带相对路径的、代码块和普通文字里出现的都按在用算；别的文件夹里有同名图、文档只写了文件名的也按在用算。
    剪藏的图按原地址（公众号、小红书是图片的 image_key）的 sha1 前 16 位起名，同一来源的同一张图几篇共用一个文件，所以要查。
    不是 UTF-8 的文件按字节找（文件名的 UTF-8 字节，NFC、NFD 两种写法，ASCII 不分大小写），找到也算在用。
    彻底读不了的（没权限、读出错）：在 Spark/、output/ 下的抛 _Unreadable（这一轮不删），别处的跳过、返回它们的名字。
    清理工具（core/cleanup.py）用的是同一套：vault_docs、NameMatcher。"""
    import unicodedata
    found: set[str] = set()
    skipped: list[str] = []
    matcher = NameMatcher(names)
    for rel, text, data, err in vault_docs(root):
        if err is not None:
            if rel.split("/")[0] in (vault.SPARK_DIRNAME, vault.REPORTS_DIRNAME):
                raise _Unreadable(f"{rel}：{err}") from None
            skipped.append(rel)
            continue
        if text is not None:
            found |= matcher.in_text(search_text(rel, text))
        elif data[:2] in UTF16_BOMS:
            found |= set(names)   # 有 BOM 却按 UTF-16 解不开：拿不准，当成每张图都在用
        else:
            found |= matcher.in_bytes(data)
    return found, skipped


def blob_sha(data: bytes) -> str:
    """跟 git / GitHub 一样的 blob sha：手机拿它跟同步过来的文件树对，看自己的修改到了没有。"""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def blob_sha_file(path: str) -> str:
    """同 blob_sha，但读文件、分块算（不把整个文件读进内存）：sha1("blob <大小>\\0" + 内容)。"""
    h = hashlib.sha1()
    h.update(b"blob %d\0" % os.path.getsize(path))
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 客户端交来的文章图片（/api/v1/sync/attachment）

class ImageRejected(ValueError):
    pass


# 文件头：扩展名跟内容对得上才收
_IMAGE_MAGIC = {
    ".jpg": lambda h: h.startswith(b"\xff\xd8\xff"),
    ".png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
    ".gif": lambda h: h.startswith((b"GIF87a", b"GIF89a")),
    ".webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
}


def image_folder(key: str) -> str:
    """图片路径 <文章文件夹>/attachments/<名> 里的文章文件夹；写法不对给空串。"""
    if not isinstance(key, str):
        return ""
    folder, sep, _name = key.rpartition("/attachments/")
    return folder if sep else ""


def receive_image(root: str, key: str, src: str) -> tuple[str, bool]:
    """收下客户端交来的一张文章图片 src，放到笔记库的 key。返回 (给人看的一句话, 这次是不是新放上的)。
    规则跟数据线收论文 PDF（core/cable_sync.receive_pdf）一样，只是名字规则换成图片的：
    - 路径：<文章文件夹>/attachments/<16 位小写十六进制>.(jpg|png|gif|webp)（clips.image_key_ok_for）；
    - attachments/ 不经符号链接指到笔记库外面；src 是普通文件；不超过 clips.MAX_IMAGE_BYTES；文件头跟扩展名对得上；
    - 只新建：电脑上已有同名的普通文件算已有，不覆盖（图片按原地址起名，同名即同一张）；同名的不是普通文件报错。
    文件名不是内容哈希，不按内容核对名字。不合规抛 ImageRejected，什么都不写。"""
    from core import atomic, clips
    if not clips.image_key_ok_for(image_folder(key), key):
        raise ImageRejected("路径不对：只收文章文件夹 attachments/ 下 16 位小写十六进制加 .jpg/.png/.gif/.webp 的图片")
    full = os.path.join(root, *key.split("/"))
    real_root = os.path.realpath(root)
    if os.path.commonpath([os.path.realpath(os.path.dirname(full)), real_root]) != real_root:
        raise ImageRejected("attachments/ 指到了笔记库外面，不写")
    if os.path.islink(src) or not os.path.isfile(src):
        raise ImageRejected("不是普通文件")
    if os.path.getsize(src) > clips.MAX_IMAGE_BYTES:
        raise ImageRejected(f"超过 {clips.MAX_IMAGE_BYTES // (1024 * 1024)}MB 上限")
    with open(src, "rb") as f:
        head = f.read(16)
    if not _IMAGE_MAGIC[os.path.splitext(key)[1].lower()](head):
        raise ImageRejected("内容跟扩展名对不上")
    if os.path.lexists(full):
        if os.path.isfile(full) and not os.path.islink(full):
            return "电脑上已经有了", False
        raise ImageRejected("电脑上同名的不是普通文件，没动它")
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if atomic.copy_new(src, full):
        return "收下了", True
    if os.path.isfile(full) and not os.path.islink(full):
        return "电脑上已经有了", False
    raise ImageRejected("电脑上同名的不是普通文件，没动它")
