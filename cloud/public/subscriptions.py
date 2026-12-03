"""公共订阅列表（云端第 1 步方案 8.1、8.3 节）：包一层 core/subscriptions_store，每次都传显式的位置。

- 文件：<数据根目录>/public/subscriptions.json；锁：<数据根目录>/public/state/locks/（cloud/public/library.py）。
- 不读 core/subscriptions_store.STORE_PATH、$SPARK_HOME，也不读写取名对照表（core/show_names）：
  传了位置时 subscriptions_store 自己就不碰它们。影响：改了名的订阅（重名、带「 - Videos」）不记对照表，
  删掉再加同一个原名时可能取到另一个名字。公共订阅只有管理员能加，第 1 步接受。
- 订阅的 output_dir 是公共库的 Spark/，文件夹按 subscriptions_store.default_folder 和 core/layout 的规则定：
  播客进 播客/<名字>，信息进 信息/<名字>。

这里不联网：探测链接（取名字和来源类型）在 cloud/processing/seam.discover 里做，由调用方先探好再交过来。
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

from core import subscriptions_store as store

from cloud.public.library import FOLDER_MAX_BYTES, PublicLibrary

KINDS = {"podcast": "podcast", "track": "track", "info": "track"}   # 命令行里信息订阅也可以写 info
DEFAULT_CATEGORY = "公共"
DuplicateSubscription = store.DuplicateSubscription
StoreCorrupt = store.StoreCorrupt


class SubscriptionError(ValueError):
    """订阅的参数不对（链接、种类、名字）。消息直接给人看。"""


def location(lib: PublicLibrary) -> store.Location:
    return store.Location(lib.subscriptions_path, lib.locks_dir)


def normalize_kind(kind: str) -> str:
    k = KINDS.get((kind or "").strip().lower())
    if not k:
        raise SubscriptionError(f"种类只能是 podcast（播客）或 track / info（信息），收到 {kind!r}")
    return k


def check_url(url: str) -> str:
    """只收 http、https 的公网链接写法（不带账号密码）。是不是内网地址由抓取那一层（core/sources）再查。"""
    text = (url or "").strip()
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        raise SubscriptionError("链接写法不对") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SubscriptionError("链接要以 http:// 或 https:// 开头")
    if parts.username or parts.password:
        raise SubscriptionError("链接里不能带账号密码")
    if any(ch.isspace() for ch in text):
        raise SubscriptionError("链接里不能有空白")
    return text


def list_all(lib: PublicLibrary, kind: Optional[str] = None) -> list[dict]:
    return store.list_all(None if kind is None else normalize_kind(kind), location=location(lib))


def get(lib: PublicLibrary, sub_id: str) -> Optional[dict]:
    return store.get(sub_id, location=location(lib))


def find(lib: PublicLibrary, ref: str) -> Optional[dict]:
    """按 id 找；找不到再按 id 的前缀找（至少 6 位，只认唯一匹配）。"""
    ref = (ref or "").strip()
    if not ref:
        return None
    items = list_all(lib)
    for it in items:
        if it.get("id") == ref:
            return it
    if len(ref) >= 6:
        hits = [it for it in items if str(it.get("id") or "").startswith(ref)]
        if len(hits) == 1:
            return hits[0]
    return None


def add(lib: PublicLibrary, *, url: str, name: str, kind: str, source_type: str,
        category: str = DEFAULT_CATEGORY) -> dict:
    """加一条公共订阅。名字和文件夹由 subscriptions_store.add 在锁里定，文件夹名不超过 FOLDER_MAX_BYTES 字节（ext4）。同一个链接、同一种已有：抛 DuplicateSubscription。"""
    url = check_url(url)
    kind = normalize_kind(kind)
    name = (name or "").strip()
    if not name:
        raise SubscriptionError("订阅要有名字")
    source_type = (source_type or "").strip() or "unknown"
    return store.add(url=url, name=name, category=(category or "").strip() or DEFAULT_CATEGORY,
                     output_dir=lib.spark_dir, source_type=source_type, auto_check=True, kind=kind,
                     location=location(lib), max_name_bytes=FOLDER_MAX_BYTES)


def set_auto_check(lib: PublicLibrary, sub_id: str, value: bool) -> Optional[dict]:
    """开关一个订阅的自动检查。没有这个订阅返回 None；有就返回改后的那一条（本来就是这个值也算）。"""
    if not isinstance(value, bool):
        raise SubscriptionError("自动检查的开关要是真或假")
    if get(lib, sub_id) is None:
        return None
    store.set_auto_check([sub_id], value, location=location(lib))
    return get(lib, sub_id)


def remove(lib: PublicLibrary, sub_id: str) -> bool:
    """只从列表里拿掉。公共库里已经出的笔记和处理记录留着。"""
    return store.delete(sub_id, location=location(lib))
