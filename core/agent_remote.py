"""手机交来的注册表操作（规格 §6、§7）：/api/v1/tasks 的 agent_op。提交即执行完。

params: {op_id, plan}；plan 是注册表里登记的新操作（旧六项走 organize_plan，不走这里）。
返回 {"op_id","action","status":"applied"|"noop","changed","skipped","warning","duplicate"}。
同一个 op_id 再交不重复执行；撤销先到（organize_undo 写了「已撤销」记录）时，后到的 plan 跳过。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Optional

from core import agent_ops, organize_remote, tag_chats, tag_organize
from core.organize_remote import PlanError, StoreFailed

OPS_NAME = "agent-remote-ops.json"
KEEP = 2000
TYPES = ("agent_op",)
_LOCK = organize_remote._LOCK     # 和 organize_remote 共用一把锁：两个表之间的先后判断不会交错


def ops_path() -> str:
    return os.path.join(tag_chats.settings_dir(), OPS_NAME)


def get_record(op_id: str) -> Optional[dict]:
    try:
        data = tag_chats.read_store(ops_path())[0] or {}
    except OSError:
        data = {}
    return next((o for o in reversed(organize_remote._ops(data)) if o["op_id"] == op_id), None)


def put_record(rec: dict) -> None:
    def change(data):
        data["ops"] = ([o for o in organize_remote._ops(data) if o["op_id"] != rec["op_id"]] + [rec])[-KEEP:]
    try:
        tag_chats.update_store(ops_path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise StoreFailed(f"记录写不进去：{e}") from e


def _instruction(plan) -> dict:
    if not isinstance(plan, dict):
        raise PlanError("plan 要是一个对象")
    name = plan.get("action")
    op = agent_ops.get(name)
    if op is None or op.legacy:
        raise PlanError("agent_op 只收注册表里的新操作" if op else f"不认识的动作：{name}")
    try:
        return tag_organize.validate_plan(dict(plan))
    except tag_organize.OrganizeError as e:
        raise PlanError(str(e)) from None


def _shas(v) -> dict:
    if v is None:
        return {}
    if not isinstance(v, dict) or not all(isinstance(k, str) and isinstance(x, str) for k, x in v.items()):
        raise PlanError("shas 要是 {路径: sha256}")
    return v


def run_plan(op_id, plan, root: str = "", now: Optional[float] = None, shas=None) -> dict:
    """shas（可选）：{路径: 预览时的 sha256}，文件类操作执行时对不上的篇跳过。"""
    op_id = organize_remote.check_op_id(op_id)
    instr = _instruction(plan)
    now = time.time() if now is None else now
    with _LOCK:
        prev = get_record(op_id)
        if prev:
            return dict(prev.get("result") or {"op_id": op_id, "action": instr["action"], "status": "noop"},
                        duplicate=True)
        other = organize_remote.get_record(op_id)
        if other and other.get("undone"):      # 撤销先到了
            result = {"op_id": op_id, "action": instr["action"], "status": "noop", "changed": 0, "skipped": 0,
                      "warning": "撤销先到了，这次没有执行", "duplicate": False}
            put_record({"op_id": op_id, "at": now, "instruction": instr, "log_op": "", "undone": True,
                        "undone_at": now, "result": result})
            return result
        log_id = uuid.uuid4().hex
        try:
            got = tag_organize.apply_instruction(instr, [], root, now, log_id=log_id, expect=_shas(shas))
        except (agent_ops.OpError, tag_organize.OrganizeError) as e:
            if organize_remote._store_trouble(str(e)):
                raise StoreFailed(str(e)) from e
            raise PlanError(str(e)) from e
        except tag_chats.StoreError as e:
            raise StoreFailed(str(e)) from e
        except OSError as e:
            raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e
        changed = len(got.get("changed") or [])
        if not got.get("warning") and not shas and instr["action"] in ("edit_front", "replace_text"):
            got["warning"] = "没带预览的 sha，按电脑上现在筛出的全部执行；升级手机版本后会只改预览过的篇"
        result = {"op_id": op_id, "action": instr["action"], "status": "applied" if changed else "noop",
                  "changed": changed, "skipped": len(got.get("skipped") or []), "warning": got.get("warning") or "",
                  "duplicate": False}
        put_record({"op_id": op_id, "at": now, "instruction": instr, "log_op": got.get("op") or "",
                    "undone": False, "result": result})
        return result


def undo(rec: dict, root: str = "", now: Optional[float] = None) -> dict:
    """撤回 agent-remote-ops 里的一条（organize_undo 调）。返回 {status, restored, skipped, warning}。"""
    now = time.time() if now is None else now
    out = {"status": "noop", "restored": 0, "skipped": 0, "warning": ""}
    if rec.get("undone"):
        return dict(out, status="duplicate")
    if rec.get("log_op"):
        try:
            got = tag_organize.undo_op(rec["log_op"], root, now)
            out.update(status="undone", restored=len(got["restored"]), skipped=len(got["skipped"]))
        except tag_organize.OrganizeError as e:
            if not str(e).startswith(organize_remote._UNDO_OK):
                raise StoreFailed(str(e)) from e
            out["warning"] = str(e)
        except tag_chats.StoreError as e:
            raise StoreFailed(str(e)) from e
        except OSError as e:
            raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e
    put_record(dict(rec, undone=True, undone_at=now))
    return out


def submit(task_type: str, params: dict) -> dict:
    if task_type != "agent_op":
        raise PlanError("不认识的任务类型")
    try:
        result = run_plan(params.get("op_id"), params.get("plan"), shas=params.get("shas"))
    except tag_chats.StoreError as e:
        raise StoreFailed(str(e)) from e
    except OSError as e:
        raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e
    return {"job_id": organize_remote._record_job("agent_op", f"智能体：{result.get('action') or '没有执行'}", result),
            "result": result}
