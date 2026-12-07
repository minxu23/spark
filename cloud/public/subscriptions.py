"""公共订阅列表（云端第 1 步方案 8.1、8.3 节）：包一层 core/subscriptions_store，每次都传显式的位置。

- 文件：<数据根目录>/public/subscriptions.json；锁：<数据根目录>/public/state/locks/（cloud/public/library.py）。
- 不读 core/subscriptions_store.STORE_PATH、$SPARK_HOME，也不读写取名对照表（core/show_names）：
  传了位置时 subscriptions_store 自己就不碰它们。影响：改了名的订阅（重名、带「 - Videos」）不记对照表，
  删掉再加同一个原名时可能取到另一个名字。公共订阅只有管理员能加，第 1 步接受。
- 订阅的 output_dir 是公共库的 Spark/，文件夹按 subscriptions_store.default_folder 和 core/layout 的规则定：
  播客进 播客/<名字>，信息进 信息/<名字>；会议进 会议/<名字>，论文进 论文/<名字>（cloud_kind）。

这里不联网：探测链接（取名字和来源类型）在 cloud/processing/seam.discover 里做，由调用方先探好再交过来。
"""

from __future__ import annotations

import os
import urllib.parse
from typing import Optional

from core import layout
from core import subscriptions_store as store

from cloud.public.library import FOLDER_MAX_BYTES, PublicLibrary

# 命令行、管理后台里可以写的种类 → (处理方式 kind, 云端种类 cloud_kind)。
# kind 只取 podcast、track（跟 core/subscriptions_store.KINDS 一致，jobs.kind 的 CHECK 也只认这两个）；
# cloud_kind 只有会议、论文写，决定 /catalog 的种类和输出文件夹（云端第 v0.3 规格 1.1 节）。
KINDS = {"podcast": ("podcast", ""), "track": ("track", ""), "info": ("track", ""),
         "meetings": ("podcast", "meetings"), "papers": ("track", "papers")}
CLOUD_KINDS = ("meetings", "papers")
CLOUD_KIND_FOLDERS = {"meetings": layout.SUMMIT_DIR, "papers": "论文"}   # 公共库 Spark/ 下的第一层文件夹
CLOUD_KIND_ITEM_KINDS = {"meetings": "meeting", "papers": "paper"}       # /latest 里条目的种类
KIND_HELP = "podcast（播客）、track / info（信息）、meetings（会议）或 papers（论文）"
MAX_PER_DAY_DEFAULT = 5
MAX_PER_DAY_RANGE = (1, 30)
DEFAULT_CATEGORY = "公共"
DuplicateSubscription = store.DuplicateSubscription
StoreCorrupt = store.StoreCorrupt


class SubscriptionError(ValueError):
    """订阅的参数不对（链接、种类、名字）。消息直接给人看。"""


def location(lib: PublicLibrary) -> store.Location:
    return store.Location(lib.subscriptions_path, lib.locks_dir)


def normalize_kind(kind: str) -> tuple[str, str]:
    """用户写的种类 → (kind, cloud_kind)：podcast、track / info、meetings、papers。cloud_kind 没有时是空串。
    不认得的抛 SubscriptionError。不经过 core/subscriptions_store.normalize_kind（它把不认得的悄悄变成 track）。"""
    got = KINDS.get((kind or "").strip().lower()) if isinstance(kind, str) else None
    if not got:
        raise SubscriptionError(f"种类只能是 {KIND_HELP}，收到 {kind!r}")
    return got


def catalog_kind(item: dict) -> str:
    """订阅在 /catalog 里的种类：cloud_kind（会议、论文）；没有就是 kind。"""
    ck = item.get("cloud_kind") if isinstance(item, dict) else None
    if isinstance(ck, str) and ck in CLOUD_KINDS:
        return ck
    k = item.get("kind") if isinstance(item, dict) else None
    return k if isinstance(k, str) else ""


def check_max_per_day(value) -> int:
    """论文订阅每天最多处理几篇：整数，1 到 30。"""
    lo, hi = MAX_PER_DAY_RANGE
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise SubscriptionError(f"每天最多处理的篇数要是 {lo} 到 {hi} 的整数")
    return value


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
    """kind 给了：meetings、papers 按 cloud_kind 筛，别的按处理方式 kind 筛（podcast 会连会议一起列出来）。"""
    items = store.list_all(location=location(lib))
    if kind is None:
        return items
    k, ck = normalize_kind(kind)
    return [it for it in items if (it.get("cloud_kind") or "") == ck and it.get("kind") == k] if ck \
        else [it for it in items if it.get("kind") == k]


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


def _free_paper_name(lib: PublicLibrary, name: str) -> str:
    """论文订阅的名字：Spark/论文/ 下已有的文件夹（含拿掉的订阅留下的）和现有订阅的名字都算已占用，重名接「 2」「 3」。
    core/layout.taken_names 不扫 论文/，这里补上。"""
    keys = {layout.name_key(r) for r in layout.RESERVED_NAMES}
    for it in store.list_all(location=location(lib)):
        for v in (it.get("name"), os.path.basename(os.path.normpath(it.get("folder") or "")) if it.get("folder") else ""):
            if isinstance(v, str) and v:
                keys.add(layout.name_key(v))
    try:
        keys.update(layout.name_key(n) for n in os.listdir(os.path.join(lib.spark_dir, CLOUD_KIND_FOLDERS["papers"])))
    except OSError:
        pass
    if layout.name_key(name) not in keys:
        return name
    base = layout.fit_name_bytes(name, FOLDER_MAX_BYTES) or name
    return layout._numbered(base, "", keys, FOLDER_MAX_BYTES)


def add(lib: PublicLibrary, *, url: str, name: str, kind: str, source_type: str,
        category: str = DEFAULT_CATEGORY, max_per_day: Optional[int] = None) -> dict:
    """加一条公共订阅。kind 是用户写的种类（podcast、track、info、meetings、papers）。
    名字和文件夹由 subscriptions_store.add 在锁里定，文件夹名不超过 FOLDER_MAX_BYTES 字节（ext4）。
    会议（kind podcast + cloud_kind meetings）放 Spark/会议/<名>，论文（kind track + cloud_kind papers）放 Spark/论文/<名>，
    cloud_kind 跟订阅一起在同一把锁里写进去（中间没有「已经是普通播客订阅」的空档）。
    max_per_day 只给论文订阅用（默认 5，1 到 30）。同一个链接、同一种已有：抛 DuplicateSubscription。"""
    url = check_url(url)
    k, ck = normalize_kind(kind)
    name = (name or "").strip()
    if not name:
        raise SubscriptionError("订阅要有名字")
    source_type = (source_type or "").strip() or "unknown"
    if max_per_day is not None and ck != "papers":
        raise SubscriptionError("每天最多处理的篇数只有论文订阅能设")
    extra: dict = {}
    parent = os.path.join(lib.spark_dir, layout.SERIES_DIR) if not ck and k == "podcast" else None
    # 普通播客一律放 播客/<名>，不走 resolve_show：同名的会议文件夹不能被认成这个播客的
    if ck == "papers":
        name = _free_paper_name(lib, name)
    if ck:
        extra["cloud_kind"] = ck
        parent = os.path.join(lib.spark_dir, CLOUD_KIND_FOLDERS[ck])
    if ck == "papers":
        extra["max_per_day"] = MAX_PER_DAY_DEFAULT if max_per_day is None else check_max_per_day(max_per_day)
    return store.add(url=url, name=name, category=(category or "").strip() or DEFAULT_CATEGORY,
                     output_dir=lib.spark_dir, source_type=source_type, auto_check=True, kind=k,
                     location=location(lib), max_name_bytes=FOLDER_MAX_BYTES,
                     folder_parent=parent, extra=extra or None)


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
