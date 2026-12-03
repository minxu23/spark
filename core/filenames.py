"""文件名、文件夹名的清洗规则。

sanitize_filename 原本在 apps/summit/pipeline.py（C6 第 4 小批搬来，那里转出同一个对象）。
节目文件夹名、订阅的默认文件夹（core/subscriptions_store.default_folder）都用它，规则只有这一份。
"""

from __future__ import annotations

import os
import re
from typing import Optional


def sanitize_filename(name: str, maxlen: int = 120) -> str:
    name = (name or "untitled").strip()
    name = re.sub(r'[\\/:*?"<>|]', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    # "." / ".." 当目录名会指向当前/上级目录；开头的点会变成隐藏文件
    name = name.lstrip(". ")
    if not name:
        name = "untitled"
    # 截断后可能刚好停在空格后面；不去掉的话再清洗一遍会得到另一个名字（少了末尾
    # 空格），订阅记下的文件夹和实际写入的文件夹就对不上了
    return name[:maxlen].rstrip()


# ---------------------------------------------------------------- 按 UTF-8 字节限长（云端第 1 步第 7b 批）
# ext4 上一个名字最多 255 字节，APFS 上最多 255 个字符。个人版的调用方都不传字节上限，名字跟以前一样；
# 云端传上限（cloud/public/library.NAME_MAX_BYTES）。


def fit_bytes(text: str, max_bytes: int) -> str:
    """text 按 UTF-8 不超过 max_bytes 字节就原样返回；超了按字节截短，不切开一个字符（按码位截），
    截完去掉末尾空白（免得再清洗一遍得到另一个名字）。同样的输入总得到同样的结果。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max(0, max_bytes)].decode("utf-8", "ignore").rstrip()


def numbered(base: str, n: int, max_bytes: Optional[int] = None) -> str:
    """重名时接序号：base_n。给了 max_bytes：先把 base 截短给「_n」留位置，接上以后整个不超过 max_bytes 字节。"""
    suffix = f"_{n}"
    if max_bytes is None:
        return base + suffix
    return fit_bytes(base, max_bytes - len(suffix)) + suffix


def fit_file_name(name: str, max_bytes: Optional[int] = None) -> str:
    """带扩展名的文件名整个不超过 max_bytes 字节：只截主名，扩展名留着。max_bytes 为 None 原样返回。"""
    if max_bytes is None:
        return name
    stem, ext = os.path.splitext(name)
    return fit_bytes(stem, max_bytes - len(ext.encode("utf-8"))) + ext
