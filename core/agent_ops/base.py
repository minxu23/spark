"""操作注册表的接口（docs/规格-备注与智能助手.md §6.1）。

一个操作 = 名字 + 分组 + 四个函数（校验、预览、执行、撤销）。智能体只能做注册表里登记的操作；
计划里的字段不在这个操作的 fields 里就拒绝（带字段名）。不允许登记删除、清空、命令、联网、搬文章这类名字（FORBIDDEN_WORDS）。

给 S6 的取数工具（read_section 等）留的位置：group="read"，不写盘，apply 返回要给模型看的内容，没有 undo。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable, Optional

GROUPS = ("tags", "rules", "files", "icons", "read")
# 名字里带这些词的不能登记：没有永久删除、清空、执行命令、联网、搬文章的操作（规格 §6.1、验收 A12、E8）
FORBIDDEN_WORDS = ("delete", "purge", "remove_all", "shell", "exec", "run", "fetch", "download", "http", "move_articles",
                   "move_files", "unlink", "rmtree", "trash")
UNDO_MAX_BYTES = 512 * 1024      # 一次操作的撤销记录最多这么大（只存位置、旧文、新文和前后指纹，不存全文）


class OpError(Exception):
    """校验、预览、执行、撤销里的拒绝。说明直接给用户看。"""


@dataclass(frozen=True)
class Operation:
    name: str
    group: str
    fields: tuple                       # 计划里允许出现的字段（含 action）
    validate: Callable[[dict, dict], dict]
    preview: Callable[[dict, dict], dict]
    apply: Callable[[dict, dict], dict]
    undo: Optional[Callable[[dict, dict], dict]] = None
    needs_mac: bool = False             # True：手机不能自己做，要交给电脑（agent_op）
    legacy: bool = False                # 旧六项：照旧走 core/tag_organize 里原来的代码
    writes: bool = True                 # False：只读（取数工具），不进操作记录


def check_name(name: str, group: str, legacy: bool = False) -> None:
    """legacy：旧六项里有 delete_rule（只删一条折叠规则，不碰文章），名字检查放过它们。"""
    if not isinstance(name, str) or not name.isidentifier() or name != name.lower():
        raise ValueError(f"操作名不合格：{name!r}")
    if group not in GROUPS:
        raise ValueError(f"分组不认识：{group}")
    if not legacy and any(w in name for w in FORBIDDEN_WORDS):
        raise ValueError(f"不允许登记这种操作：{name}")


def check_fields(plan: dict, op: Operation) -> None:
    """计划里有这个操作不认识的字段就拒绝（带字段名）。"""
    if not isinstance(plan, dict):
        raise OpError("指令要是一个 JSON 对象")
    unknown = [str(k) for k in plan if k not in op.fields]
    if unknown:
        raise OpError(f"不认识的字段：{'、'.join(unknown)}")


def check_undo_size(data) -> None:
    """撤销记录不超过 UNDO_MAX_BYTES；超了拒绝（在校验、预览时就调，别等写完才发现）。"""
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > UNDO_MAX_BYTES:
        raise OpError("改动太大，请缩小范围")
