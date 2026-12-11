"""智能体的操作注册表（docs/规格-备注与智能助手.md §6）。

- base.py：Operation、OpError、字段和大小检查。
- legacy.py：旧六项（add_tag、remove_tag、merge、query、fold、delete_rule）登记成操作；代码还在 core/tag_organize.py 里（_legacy_ 前缀）。
- writer.py：统一写盘 write_batch。

公开的入口还是 core/tag_organize 的 validate_plan、preview、apply_instruction、undo_op，它们按动作名转发到这里。
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Optional

from core.agent_ops import base
from core.agent_ops.base import OpError, Operation, UNDO_MAX_BYTES  # noqa: F401

_REGISTRY: dict[str, Operation] = {}
_LEGACY_LOADED = False


def register(op: Operation) -> Operation:
    base.check_name(op.name, op.group, op.legacy)
    if op.name in _REGISTRY:
        raise ValueError(f"操作已经登记过：{op.name}")
    _REGISTRY[op.name] = op
    return op


def unregister(name: str) -> None:
    """测试用：拿掉一个登记。"""
    _REGISTRY.pop(name, None)


def _ensure() -> None:
    global _LEGACY_LOADED
    if not _LEGACY_LOADED:
        _LEGACY_LOADED = True
        from core.agent_ops import legacy
        legacy.register_all()
        from core.agent_ops import icons
        icons.register_all()
        from core.agent_ops import files
        files.register_all()


def get(name) -> Optional[Operation]:
    _ensure()
    return _REGISTRY.get(name) if isinstance(name, str) else None


def names(group: str = "") -> list[str]:
    _ensure()
    return [n for n, o in _REGISTRY.items() if not group or o.group == group]


def validated(op: Operation, raw: dict) -> dict:
    """字段检查 + 这个操作自己的校验。"""
    base.check_fields(raw, op)
    return op.validate(raw, {})


def record_op(op_name: str, instruction: dict, data: dict, *, log_id: str = "", now: Optional[float] = None,
              changed: int = 0) -> str:
    """新操作记进操作记录（core/tag_organize.LOG_KEEP 条）：{id, at, action, op_name, instruction, data, undone}。
    data 是撤销要用的东西（位置、旧文、新文、前后指纹），超过 UNDO_MAX_BYTES 拒绝。返回记录 id；记不上返回空串。"""
    from core import tag_chats, tag_organize
    base.check_undo_size(data)
    op = {"id": log_id or uuid.uuid4().hex, "at": time.time() if now is None else now, "action": op_name,
          "op_name": op_name, "instruction": instruction, "data": data, "n_changed": changed, "undone": False}
    try:
        tag_organize._log_op(op)
    except (tag_chats.StoreError, OSError):
        return ""
    return op["id"]


def sha_of(text: str) -> str:
    from core.agent_ops import writer
    return writer.sha(text)
