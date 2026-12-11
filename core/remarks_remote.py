"""手机交来的备注（规格 §4、§7）：/api/v1/tasks 的 remark_set。提交即执行完，落在注册表的 organize 类。

params: {op_id, target, note, base_note}
  target: {"kind": "item", "folder": "播客/某节目", "id": "<条目 id>"} 或 {"kind": "source", "rel": "播客/某节目"}
  base_note: 手机改之前看到的备注；空串表示那时没有备注。
返回 {"status": "applied"|"same"|"conflict", "cur": "<现在服务端的备注>", "op_id": ..., "duplicate": bool}
- 同一个 op_id 再交：不重复写，回第一次的结果（duplicate: true）。
- conflict：服务端已经有别的备注，且不是手机看到的那份。手机的内容存进 settings 目录的 remark-conflicts.json，服务端的不动。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional

from core import remarks, tag_chats

OPS_NAME = "remark-remote-ops.json"
CONFLICTS_NAME = "remark-conflicts.json"
KEEP = 2000
CONFLICTS_KEEP = 200
TYPES = ("remark_set",)
_LOCK = threading.RLock()


class PlanError(ValueError):
    """交来的内容不对：不要再交。"""


class StoreFailed(RuntimeError):
    """写文件出错：稍后再交。"""


def ops_path() -> str:
    return os.path.join(tag_chats.settings_dir(), OPS_NAME)


def conflicts_path() -> str:
    return os.path.join(tag_chats.settings_dir(), CONFLICTS_NAME)


def _check_op_id(op_id) -> str:
    from core import organize_rules
    if not isinstance(op_id, str) or not organize_rules.RULE_ID_RE.fullmatch(op_id):
        raise PlanError("op_id 要是 12 位十六进制（小写）")
    return op_id


def _target(raw) -> dict:
    if not isinstance(raw, dict):
        raise PlanError("target 要是一个对象")
    kind = raw.get("kind")
    if kind == "item":
        extra = set(raw) - {"kind", "folder", "id"}
        if extra or not isinstance(raw.get("folder"), str) or not isinstance(raw.get("id"), str) \
                or not raw["folder"] or not raw["id"]:
            raise PlanError("item 要带 folder 和 id（都是字符串）")
        return {"kind": "item", "folder": raw["folder"], "id": raw["id"]}
    if kind == "source":
        if set(raw) - {"kind", "rel"} or not isinstance(raw.get("rel"), str) or not raw["rel"]:
            raise PlanError("source 要带 rel（字符串）")
        return {"kind": "source", "rel": raw["rel"]}
    raise PlanError("target.kind 要是 item 或 source")


def _records(data: dict) -> list:
    raw = data.get("ops")
    return [o for o in raw if isinstance(o, dict) and isinstance(o.get("op_id"), str)] if isinstance(raw, list) else []


def get_record(op_id: str) -> Optional[dict]:
    try:
        data = tag_chats.read_store(ops_path())[0] or {}
    except OSError:
        data = {}
    return next((o for o in reversed(_records(data)) if o["op_id"] == op_id), None)


def _put(rec: dict) -> None:
    def change(data):
        data["ops"] = ([o for o in _records(data) if o["op_id"] != rec["op_id"]] + [rec])[-KEEP:]
    try:
        tag_chats.update_store(ops_path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise StoreFailed(f"记录写不进去：{e}") from e


def save_conflict(target: dict, note: str, base: str, cur: str, op_id: str, now: float) -> None:
    """手机的那份存下来（不丢），等人看。"""
    entry = {"op_id": op_id, "at": now, "target": target, "phone_note": note, "base_note": base, "server_note": cur}

    def change(data):
        items = [x for x in data.get("items") or [] if isinstance(x, dict) and x.get("op_id") != op_id]
        data["items"] = (items + [entry])[-CONFLICTS_KEEP:]
    try:
        tag_chats.update_store(conflicts_path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise StoreFailed(f"冲突记录写不进去：{e}") from e


def run(params: dict, root: str = "", now: Optional[float] = None) -> dict:
    op_id = _check_op_id(params.get("op_id"))
    target = _target(params.get("target"))
    note = params.get("note")
    base = params.get("base_note")
    if not isinstance(note, str):
        raise PlanError("note 要是字符串")
    if not isinstance(base, str):
        raise PlanError("base_note 要是字符串（没有备注就给空串）")
    now = time.time() if now is None else now
    with _LOCK:
        prev = get_record(op_id)
        if prev and isinstance(prev.get("result"), dict):
            return dict(prev["result"], duplicate=True)
        try:
            if target["kind"] == "item":
                out = remarks.set_item(target["folder"], target["id"], note, base, root)
                res = {"status": out["status"], "cur": out["note"]}
            else:
                out = remarks.write_source(target["rel"], note, base, "", root)
                res = {"status": out["status"], "cur": out["note"]}
        except remarks.Conflict as e:
            res = {"status": "conflict", "cur": e.cur}
            save_conflict(target, remarks.check_note(note), remarks.norm(base), e.cur, op_id, now)
        except remarks.StoreFailed as e:
            raise StoreFailed(str(e)) from e
        except remarks.RemarkError as e:
            raise PlanError(str(e)) from e
        res = dict(res, op_id=op_id, duplicate=False)
        _put({"op_id": op_id, "at": now, "target": target, "result": res})
        return res


def submit(task_type: str, params: dict) -> dict:
    """同 core/organize_remote.submit：返回 {job_id, result}。"""
    from core import organize_remote
    if task_type != "remark_set":
        raise PlanError("不认识的任务类型")
    try:
        result = run(params)
    except tag_chats.StoreError as e:
        raise StoreFailed(str(e)) from e
    except OSError as e:
        raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e
    return {"job_id": organize_remote._record_job(task_type, "备注", result), "result": result}
