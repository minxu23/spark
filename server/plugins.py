"""插件表（D5）：哪些 app 挂到哪个前缀、哪些后台功能只在 Mac 上起。

插件是一行数据：名字 → 导入路径。默认那一份（DEFAULT）就是 spark.py 一直加载的全部。
- 网页 app（summit、notes、read、review）是必需的：导入失败说明代码有错，服务不起，直接报出来；
- 各网页 app 的目录和挂载前缀：
    apps/summit   → /summit
    apps/insight  → /insight，另挂老路径 /notes（同一个 app 对象挂两次，见下面 legacy_mounts）
    apps/read     → /read
    apps/review   → /review
  /notes 是老路径：Mac App（apps/macos/）和 web/ 还在用 /notes/... 的页面和 JSON 接口。
  这两处改成 /insight 以后再删掉 /notes。插件名 "notes" 不跟着改：它是配置里的值（--plugins、server.json）；
- 数据线同步（cable）只在 macOS 上加载（要 Xcode 的 xcrun）。别的平台上跳过，记一行日志；
  它是可选的：导入或启动出错也只记一行日志，主服务照常起。

core/ 不 import apps/（tests/test_core_boundary.py），所以这张表放在 core/ 外面。
"""

from __future__ import annotations

import importlib
import logging
import sys
from dataclasses import dataclass
from types import ModuleType
from typing import Callable, Optional

log = logging.getLogger("spark.server")

# 当前平台。测试把它改成 "linux" 来模拟别的平台（不去改 sys.platform）
PLATFORM = sys.platform


@dataclass(frozen=True)
class Plugin:
    name: str
    module: str                                   # 导入路径
    mount: str = ""                               # 网页 app 挂在哪个前缀下（挂的是模块的 app）
    legacy_mounts: tuple[str, ...] = ()           # 老前缀：同一个 app 再挂一次，老客户端照常用（GET、POST 都不转发）
    required: bool = False                        # 必需的导入失败时服务不起；可选的跳过并记日志
    platforms: tuple[str, ...] = ()               # 只在这些平台上加载；空表示所有平台
    attach: Optional[Callable[[ModuleType], None]] = None   # 组装网页时调（不起线程）
    start: Optional[Callable[[ModuleType], None]] = None    # 起后台服务时调


def _attach_reader(mod: ModuleType) -> None:
    # 阅读页起草读后感时看一眼：本机 Ollama 有任务在跑就先不起草
    from server import hub
    mod.busy_jobs = hub._job_count


def _start_cable(mod: ModuleType) -> None:
    from core.services import direct as services_direct
    # 数据线同步时从手机发件箱收来的任务，也经同一个入口调服务函数（决定 6）
    mod.configure(services_direct.DIRECT)
    # 用数据线插上手机就自动同步：带回手机上添加的任务、生成好的复盘和报告、阅读记录
    mod.start_auto()


REGISTRY: dict[str, Plugin] = {p.name: p for p in (
    Plugin("summit", "apps.summit.server", mount="/summit", required=True),
    # /notes 是老路径，计划在 Mac App 和 web/ 改用 /insight 以后删掉
    Plugin("notes", "apps.insight.server", mount="/insight", legacy_mounts=("/notes",), required=True),
    Plugin("read", "apps.read.server", mount="/read", required=True, attach=_attach_reader),
    Plugin("review", "apps.review.server", mount="/review", required=True),
    Plugin("cable", "core.cable_sync", platforms=("darwin",), start=_start_cable),
)}

DEFAULT: tuple[str, ...] = ("summit", "notes", "read", "review", "cable")


class PluginError(RuntimeError):
    pass


@dataclass(frozen=True)
class Loaded:
    plugin: Plugin
    module: ModuleType


def select(names: Optional[tuple[str, ...]]) -> list[Plugin]:
    """按配置挑出插件（None 用默认那一份）；不认识的名字报错。"""
    chosen = DEFAULT if names is None else names
    unknown = [n for n in chosen if n not in REGISTRY]
    if unknown:
        raise PluginError(f"不认识的插件：{', '.join(unknown)}（认识的：{', '.join(REGISTRY)}）")
    return [REGISTRY[n] for n in dict.fromkeys(chosen)]


def load(names: Optional[tuple[str, ...]]) -> list[Loaded]:
    """导入挑出来的插件。平台不对的跳过；可选的导入失败跳过；都记一行日志。必需的导入失败往外抛。"""
    out = []
    for p in select(names):
        if p.platforms and PLATFORM not in p.platforms:
            log.warning("插件 %s 没加载：只在 %s 上用，当前平台是 %s", p.name, "/".join(p.platforms), PLATFORM)
            continue
        try:
            mod = importlib.import_module(p.module)
        except Exception as e:   # noqa: BLE001  ImportError 以外的导入期错误也算导入失败
            if p.required:
                raise
            log.warning("插件 %s 没加载：导入 %s 失败（%s: %s）。这项功能关闭，服务照常运行",
                        p.name, p.module, type(e).__name__, e)
            continue
        out.append(Loaded(p, mod))
    return out


def attach_all(loaded: list[Loaded]) -> None:
    for item in loaded:
        if item.plugin.attach:
            item.plugin.attach(item.module)


def start_all(loaded: list[Loaded]) -> None:
    """起各插件的后台服务。可选插件出错只记一行日志；必需的往外抛。"""
    for item in loaded:
        if not item.plugin.start:
            continue
        try:
            item.plugin.start(item.module)
        except Exception as e:   # noqa: BLE001
            if item.plugin.required:
                raise
            log.warning("插件 %s 的后台服务没启动（%s: %s）。这项功能关闭，服务照常运行",
                        item.plugin.name, type(e).__name__, e)
