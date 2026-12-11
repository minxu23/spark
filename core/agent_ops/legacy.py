"""旧六项登记成操作。代码没有搬：原来的函数在 core/tag_organize.py，改名带 _legacy_ 前缀（公开名字转发到注册表，
旧六项再转回这里的 _legacy_ 函数，不绕圈）。这样旧测试、旧操作记录（没有 op_name 的）行为一点不变。
"""
from __future__ import annotations

from core import agent_ops
from core.agent_ops.base import Operation


def _to(name: str):
    def fn(*args):
        from core import tag_organize
        return getattr(tag_organize, name)(*args)
    return fn


def _validate(plan, _ctx):
    from core import tag_organize
    return tag_organize._legacy_validate_plan(plan)


def _preview(plan, ctx):
    from core import tag_organize
    return tag_organize._legacy_preview(plan, ctx["lib"])


def _apply(plan, ctx):
    from core import tag_organize
    return tag_organize._legacy_apply_instruction(plan, ctx.get("paths") or [], ctx.get("root", ""), ctx.get("now"),
                                                  ctx.get("rule_id"), ctx.get("log_id"))


def _undo(record, ctx):
    from core import tag_organize
    return tag_organize._legacy_undo_op(record["id"], ctx.get("root", ""), ctx.get("now"))


_GROUP = {"add_tag": "tags", "remove_tag": "tags", "merge": "tags", "query": "read", "fold": "rules",
          "delete_rule": "rules"}
_FIELDS = ("action", "tag", "where", "src", "dst", "suggest", "name", "rule")


def register_all() -> None:
    from core import tag_organize
    for name in tag_organize.ACTIONS:
        agent_ops.register(Operation(name=name, group=_GROUP[name], fields=_FIELDS, validate=_validate,
                                     preview=_preview, apply=_apply, undo=_undo, legacy=True,
                                     writes=name != "query"))
