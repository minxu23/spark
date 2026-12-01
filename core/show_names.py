"""新节目、新订阅的取名对照表（docs/笔记库分层方案.md §2.6）：让取名幂等。

core/layout.show_name 会改名（去掉「 - Videos」、重名加「 Podcast」「 2」）。改了名以后原名永远不是一个文件夹，
下一次同一个原名再来（老版手机每期都按 Spark/Foo - Videos 交来、重复的新建节目、同一个频道多次处理）
如果重新取名，就会因为上一次建的文件夹而再错开一个（Foo、Foo Podcast、Foo Podcast 2）。
所以改了名就记一笔：键是「种类:清洗并 NFC、不分大小写的原名」（layout.name_key），值是定下的文件夹（相对 Spark/）。
下次先查表：记的文件夹还在（按最后一段用 layout.resolve_show 找，新老布局都认；信息订阅在 信息/、信息跟进/ 下找），
就沿用它的名字；不在了（删了）才重新取名。

文件：$SPARK_HOME/state/show-names.json，原子写入，写时拿跨进程锁（core/paths.state_lock）。
第 6 批迁移工具改节目文件夹名时，要同步改这张表的值（按最后一段找也能找到挪了层的，改名的找不到）。
读不出来当空表（只是少记几笔，最多回到不幂等的老行为）。
"""

from __future__ import annotations

import json
import os
import threading
from typing import Optional

from core import atomic, layout

NAME = "show-names"
_LOCK = threading.Lock()


def path() -> str:
    from core import paths
    return os.path.join(paths.spark_home(), "state", NAME + ".json")


def _group(kind: str) -> str:
    """podcast 订阅和临时链接的 series 是同一类（都进 播客/）。"""
    if kind == "summit":
        return "summit"
    if kind == "track":
        return "track"
    return "series"


def key(raw: str, kind: str) -> str:
    return f"{_group(kind)}:{layout.name_key(raw)}"


def _load() -> dict:
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v} \
        if isinstance(data, dict) else {}


def _exists(spark_dir: str, rel: str, kind: str) -> str:
    """记下的文件夹现在叫什么（最后一段）；不在了返回空串。"""
    name = rel.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not name or not spark_dir:
        return ""
    if _group(kind) == "track":
        return name if any(os.path.isdir(os.path.join(spark_dir, t, name)) for t in layout.TRACK_DIRNAMES) else ""
    return name if layout.resolve_show(spark_dir, name) else ""


def lookup(spark_dir: str, raw: str, kind: str) -> Optional[str]:
    """表里记过这个原名、记的文件夹还在：返回那个文件夹的名字。否则 None。只读。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    rel = _load().get(key(raw, kind))
    return (_exists(spark_dir, rel, kind) or None) if rel else None


def remember(spark_dir: str, raw: str, kind: str, folder: str) -> None:
    """记下：这个原名定成了 folder（绝对路径；记成相对 spark_dir 的写法，不在它下面就记文件夹名）。
    写不进去不算错（取名照样成立，只是下次可能不幂等）。"""
    if not isinstance(raw, str) or not raw.strip() or not folder:
        return
    try:
        rel = os.path.relpath(folder, spark_dir) if spark_dir else os.path.basename(folder)
    except ValueError:
        rel = os.path.basename(folder)
    if rel.startswith(".."):
        rel = os.path.basename(os.path.normpath(folder))
    rel = rel.replace(os.sep, "/")
    from core import paths
    try:
        with _LOCK, paths.state_lock(NAME):
            table = _load()
            k = key(raw, kind)
            if table.get(k) == rel:
                return
            table[k] = rel
            os.makedirs(os.path.dirname(path()), exist_ok=True)
            atomic.write_json(path(), table, indent=1)
    except OSError:
        pass
