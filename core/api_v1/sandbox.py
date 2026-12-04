"""/api/v1/ 的路径沙箱（决定 8）：路径参数必须是相对笔记库的规范路径。

规范路径的写法：
- 用 "/" 分段，不以 "/" 开头，不以 "/" 结尾，没有空段；
- 没有以 "." 开头的段：既挡住 "." 和 ".."，也挡住 .obsidian、.git、.trash 这类目录，
  免得写接口改到 Obsidian 插件和设置、git hooks。以后确实要放行某个点开头目录，单独加白名单；
- 不含反斜杠、空字节和其他控制字符；
- 不以盘符（如 "C:"）或 "~" 开头。
符合写法以后，再解开符号链接核对：真实位置必须还在笔记库根目录里。
笔记库里指向库内的符号链接照常放行；指向库外的一律拒绝。

限制：核对和真正读写之间，别人可能把某一级换成符号链接。
要写文件的接口（D3）在打开文件时还要再防一次（例如 O_NOFOLLOW）。
"""

from __future__ import annotations

import os
import re

from core.api_v1.errors import ApiError

_DRIVE = re.compile(r"^[A-Za-z]:")
# 读接口（dot_file）放行的点开头文件夹：(第一段, 第二段)。写接口一律不放行
DOT_DIRS_READABLE = {("Spark", ".fold-digests")}
MAX_PATH_LEN = 1024


def _bad(message: str) -> ApiError:
    return ApiError(400, "bad_path", message)


def check_relative(rel, *, dot_file: bool = False) -> list[str]:
    """只看写法，不碰磁盘。合规返回分好的段，不合规抛 ApiError(400, "bad_path")。

    dot_file：放行最后一段（文件名）以点开头，例如 .manifest.json。只给读接口用（/api/v1/sync/file 下载）：
    数据线同步本来就把这类文件拷给手机（core/cable_sync.sync_files）。"." 和 ".." 照样拒绝；文件夹段照样不许点开头，
    只有一个白名单：Spark/.fold-digests/<文件>（折叠组综述，DOT_DIRS_READABLE），也只在 dot_file 时放行。"""
    if not isinstance(rel, str) or not rel:
        raise _bad("路径不能为空")
    if len(rel) > MAX_PATH_LEN:
        raise _bad("路径太长")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in rel):
        raise _bad("路径里有控制字符")
    if "\\" in rel:
        raise _bad("路径要用 / 分隔")
    if rel.startswith("/"):
        raise _bad("路径要相对笔记库，不能是绝对路径")
    if _DRIVE.match(rel):
        raise _bad("路径不能带盘符")
    if rel.startswith("~"):
        raise _bad("路径不能以 ~ 开头")
    parts = rel.split("/")
    for i, p in enumerate(parts):
        if p == "":
            raise _bad("路径里有空段或多余的 /")
        if p.startswith(".") and not (dot_file and i == len(parts) - 1 and p not in (".", "..")) \
                and not (dot_file and i == 1 and len(parts) == 3 and (parts[0], p) in DOT_DIRS_READABLE):
            raise _bad("路径里不能有以 . 开头的段（包括 . 和 ..）")
    return parts


def _inside(root_real: str, target: str) -> bool:
    return target == root_real or target.startswith(root_real.rstrip(os.sep) + os.sep)


def resolve(root: str, rel, *, dot_file: bool = False) -> str:
    """把相对笔记库的路径换成安全的绝对路径（已解开符号链接）。

    root：笔记库根目录。rel：客户端给的相对路径。
    不合规或越界抛 ApiError(400, "bad_path")。文件不存在不算错，由调用方判断。
    """
    parts = check_relative(rel, dot_file=dot_file)
    if not root:
        raise ApiError(500, "vault_unavailable", "没有设置笔记库")
    root_real = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root_real, *parts))
    if not _inside(root_real, target):
        raise _bad("路径越出了笔记库")
    return target


def vault_path(rel, *, dot_file: bool = False) -> str:
    """按当前设置的笔记库根目录做 resolve。"""
    from core import vault
    return resolve(vault.vault_root(), rel, dot_file=dot_file)
