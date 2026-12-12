"""手机交来的整理改动（docs/方案-Spark智能体与折叠综述.md 第 3、5 节）：/api/v1/tasks 的 organize_plan、organize_undo，
另有 agent_name、fold_digest 两种（手机改了名字、写了综述，交给电脑写进笔记库：这两个文件在点开头的位置，
走不了 /api/v1/sync 的推送）。

organize_plan {op_id, plan, said, paths?}：
- op_id 是手机给的 12 位十六进制。同一个 op_id 只执行一次：执行过的（不管成没成）记在设置目录的
  organize-remote-ops.json（留最近 KEEP 条），再交来原样回上次的结果（duplicate: true）。
- plan 先过 core/tag_organize.validate_plan，只收 fold、delete_rule、add_tag、remove_tag、merge。fold 带手机给的规则 id
  （plan.id，12 位十六进制），存规则时用这个 id。
- 执行跟 Mac 上点「执行」一样：core/tag_organize.apply_instruction，进操作记录（tag-organize-log.json），能撤销。
- add_tag、remove_tag：paths 给了只认这些（仍然命中、仍然要改的）；没给就是按现在的笔记库筛出来、要改的全部（同预览里全勾上）。
- merge {src, dst}：只改别名表（.tags.json），跟 Mac 上点「执行」一样；不看 paths，撤销还原别名。
- 已经是这样了（同样条件的 fold 已经有了、要删的规则已经没了、要加减的标签都已经是这样）：按成功算（status: noop），不改东西。
organize_undo {op_id}：按 op_id 找到那次执行，用 core/tag_organize.undo_op 精确撤回（加标签只去掉当时真加上的）。
找不到、noop 的、已经撤过的、操作记录里已经没有了：都按成功算。undo 先到（那次的 plan 还没交来）：记一笔「已撤销」，
之后 plan 交来就不执行。

结果是同步的：提交时就执行完，任务记成已结束（注册表的 organize 类），GET /tasks/organize/<id> 拿结果。
plan 不对回 PlanError（接口回 400，手机别再交）；写文件出错回 StoreFailed（接口回 503，手机稍后再交）。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Optional

from core import jobs, tag_chats

OPS_NAME = "organize-remote-ops.json"
KEEP = 2000
PLAN_ACTIONS = ("fold", "delete_rule", "add_tag", "remove_tag", "merge")
SAID_CHARS = 500
JOB_KIND = "organize"
PROGRESS_KEYS = ("type", "state", "text", "done", "error", "result")
RETENTION_SECONDS = 24 * 3600
MAX_COMPLETED = 200

_LOCK = threading.RLock()          # 查 op_id → 执行 → 记下，整个拿着
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
jobs.REGISTRY.register(JOB_KIND, table=lambda: _JOBS, lock=_JOBS_LOCK)


class PlanError(ValueError):
    """交来的内容不对：不要再交。"""


class StoreFailed(RuntimeError):
    """写文件出错：稍后再交。"""


def ops_path() -> str:
    return os.path.join(tag_chats.settings_dir(), OPS_NAME)


def _ops(data: dict) -> list[dict]:
    raw = data.get("ops")
    return [o for o in raw if isinstance(o, dict) and isinstance(o.get("op_id"), str)] if isinstance(raw, list) else []


def get_record(op_id: str) -> Optional[dict]:
    try:
        data = tag_chats.read_store(ops_path())[0] or {}
    except OSError:
        data = {}
    return next((o for o in reversed(_ops(data)) if o["op_id"] == op_id), None)


def _put_record(rec: dict) -> None:
    def change(data):
        data["ops"] = ([o for o in _ops(data) if o["op_id"] != rec["op_id"]] + [rec])[-KEEP:]
    try:
        tag_chats.update_store(ops_path(), change)
    except (tag_chats.StoreError, OSError) as e:
        raise StoreFailed(f"记录写不进去：{e}") from e


def _store_trouble(message: str) -> bool:
    """core/tag_chats.update_store 的几句话（写不进去、读不出来）：是一时的文件问题，稍后再交。
    「更新版本的 Spark 写的」不算：再交多少次也一样，按内容不对回（手机别再交）。"""
    return any(k in message for k in ("写不进去", "读不出来"))


def check_op_id(op_id) -> str:
    from core import organize_rules
    if not isinstance(op_id, str) or not organize_rules.RULE_ID_RE.fullmatch(op_id):
        raise PlanError("op_id 要是 12 位十六进制（小写）")
    return op_id


def _instruction(plan) -> tuple[dict, Optional[str]]:
    """plan → (规范化的指令, fold 的规则 id)。"""
    from core import organize_rules, tag_organize
    if not isinstance(plan, dict):
        raise PlanError("plan 要是一个对象")
    plan = dict(plan)
    action = plan.get("action")
    if action not in PLAN_ACTIONS:
        raise PlanError("手机交来的整理只收 " + "、".join(PLAN_ACTIONS))
    rule_id = plan.pop("id", None)
    if action == "fold":
        try:
            organize_rules.check_rule_id(rule_id)
        except organize_rules.RulesError:
            raise PlanError("fold 要带规则 id（12 位十六进制）") from None
    elif rule_id is not None:
        raise PlanError(f"{action} 不带 id")
    try:
        return tag_organize.validate_plan(plan), rule_id
    except tag_organize.OrganizeError as e:
        raise PlanError(str(e)) from None


def _paths(raw) -> Optional[list[str]]:
    from core import tag_organize
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > tag_organize.PATHS_MAX or not all(isinstance(p, str) for p in raw):
        raise PlanError("paths 要是路径列表")
    return raw


def _remove_record(op_id: str) -> None:
    """去掉一条（执行中的那条，执行时发现内容不对）。去不掉不要紧：留着的「执行中」下次交来会重新执行。"""
    def change(data):
        data["ops"] = [o for o in _ops(data) if o["op_id"] != op_id]
    try:
        tag_chats.update_store(ops_path(), change)
    except (tag_chats.StoreError, OSError):
        pass


def _result_from_log(op_id: str, instr: dict, op: dict) -> dict:
    """「执行中」的那条在操作记录里已经有了（上次执行完、记结果时出了错）：按操作记录拼出结果。"""
    rule = op.get("rule") if isinstance(op.get("rule"), dict) else {}
    changes = op.get("changes") if isinstance(op.get("changes"), list) else []
    return {"op_id": op_id, "action": instr["action"], "status": "applied", "changed": len(changes), "skipped": 0,
            "rule": rule.get("id") or instr.get("rule") or "", "warning": op.get("warning") or "", "duplicate": False}


def _execute(instr: dict, rule_id: Optional[str], want: Optional[list], op_id: str, log_id: str,
             root: str, now: float) -> tuple[dict, str]:
    """真正执行：(结果, 操作记录 id，没改动是 "")。内容不对抛 PlanError，文件出错抛 StoreFailed。"""
    from core import organize_rules, tag_organize
    base = {"op_id": op_id, "action": instr["action"], "status": "noop", "changed": 0, "skipped": 0,
            "rule": rule_id or instr.get("rule") or "", "warning": "", "duplicate": False}
    try:
        same = organize_rules.same_where(instr["where"], root) if instr["action"] == "fold" else None
        if same:
            base.update(rule=same["id"], warning=f"已经有一条条件一样的规则「{same['name']}」")
            return base, ""
        if instr["action"] == "delete_rule" and not any(r["id"] == instr["rule"] for r in organize_rules.load(root)):
            base["warning"] = "这条规则已经不在了"
            return base, ""
        if instr["action"] == "merge":
            from core import tags
            lib = tag_organize._library(root)
            a = lib["index"]["aliases"]
            dst = tags.resolve(instr["dst"], a)
            if all(tags.resolve(x, a) == dst for x in instr["src"]):
                base["warning"] = "这几个标签已经并在一起了"
                return base, ""
        if instr["action"] in ("add_tag", "remove_tag") and want is None:
            lib = tag_organize._library(root)
            want = [it["path"] for it in tag_organize.preview(instr, lib)["items"]]
        got = tag_organize.apply_instruction(instr, want or [], root, now, rule_id=rule_id, log_id=log_id)
    except tag_organize.OrganizeError as e:
        if _store_trouble(str(e)):
            raise StoreFailed(str(e)) from e
        raise PlanError(str(e)) from e
    except tag_chats.StoreError as e:
        raise StoreFailed(str(e)) from e
    except OSError as e:
        raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e
    changed = len(got["changed"]) or (1 if got.get("rule") else 0)
    base.update(status="applied" if changed else "noop", changed=len(got["changed"]),
                skipped=len(got["skipped"]), warning=got.get("warning") or "")
    if got.get("rule"):
        base["rule"] = got["rule"]
    return base, got["op"]


def run_plan(op_id, plan, said="", paths=None, root: str = "", now: Optional[float] = None) -> dict:
    """执行一条手机交来的指令。返回 {op_id, action, status: applied|noop, changed, skipped, rule, warning, duplicate}。

    先记一条「执行中」（state: running，带事先定好的操作记录 id），再执行，最后记结果（state: done）。
    执行完、记结果时出错（接口回 503）：手机再交时看到「执行中」，操作记录里有这个 id 就按它拼出结果、补记，
    之后照样能撤销；没有就再执行一次（还用同一个 id）。执行时内容不对：去掉「执行中」那条（不对的不记）。"""
    from core import tag_organize
    op_id = check_op_id(op_id)
    instr, rule_id = _instruction(plan)
    want = _paths(paths)
    said = said[:SAID_CHARS] if isinstance(said, str) else ""
    now = time.time() if now is None else now
    with _LOCK:
        prev = get_record(op_id)
        if prev and (prev.get("undone") or prev.get("state") != "running"):
            return dict(prev.get("result") or {"op_id": op_id, "action": instr["action"], "status": "noop"}, duplicate=True)
        if prev:
            log_id = prev.get("log_op") or uuid.uuid4().hex
            logged = tag_organize.get_op(log_id)
            if logged:
                result = _result_from_log(op_id, instr, logged)
                _put_record(dict(prev, log_op=log_id, state="done", result=result))
                return dict(result, duplicate=True)
        else:
            log_id = uuid.uuid4().hex
        rec = {"op_id": op_id, "at": now, "said": said, "instruction": instr, "log_op": log_id, "state": "running",
               "undone": False, "result": None}
        _put_record(rec)
        try:
            result, done_log = _execute(instr, rule_id, want, op_id, log_id, root, now)
        except PlanError:
            _remove_record(op_id)
            raise
        _put_record(dict(rec, log_op=done_log, state="done", result=result))
        return result


_UNDO_OK = ("操作记录里没有这次了", "这次已经撤销过了")   # tag_organize.undo_op 的这两句按撤销成功算


def run_undo(op_id, root: str = "", now: Optional[float] = None) -> dict:
    """撤回手机交来的一次。返回 {op_id, status: undone|noop|not_found|duplicate, restored, skipped, warning}。
    操作记录里已经没有这次、这次已经撤过：按成功算。文件出错：抛 StoreFailed，记录不改（手机稍后再交）。"""
    from core import tag_organize
    op_id = check_op_id(op_id)
    now = time.time() if now is None else now
    with _LOCK:
        rec = get_record(op_id)
        out = {"op_id": op_id, "status": "noop", "restored": 0, "skipped": 0, "warning": ""}
        if rec is None:
            from core import agent_remote      # agent_op 交的执行记在另一张表里（agent-remote-ops.json）
            arec = agent_remote.get_record(op_id)
            if arec is not None:
                got = agent_remote.undo(arec, root, now)
                return dict(out, status=got["status"], restored=got["restored"], skipped=got["skipped"],
                            warning=got["warning"])
            agent_remote.put_record({"op_id": op_id, "at": now, "instruction": None, "log_op": "", "undone": True,
                                     "undone_at": now,
                                     "result": {"op_id": op_id, "action": "", "status": "noop", "changed": 0,
                                                "skipped": 0, "warning": "撤销先到了，这次没有执行",
                                                "duplicate": False}})
            _put_record({"op_id": op_id, "at": now, "said": "", "instruction": None, "log_op": "", "state": "done",
                         "undone": True, "undone_at": now,
                         "result": {"op_id": op_id, "action": "", "status": "noop", "changed": 0, "skipped": 0, "rule": "",
                                    "warning": "撤销先到了，这次没有执行", "duplicate": False}})
            return dict(out, status="not_found")
        if rec.get("undone"):
            return dict(out, status="duplicate")
        if rec.get("log_op"):
            try:
                got = tag_organize.undo_op(rec["log_op"], root, now)
                out.update(status="undone", restored=len(got["restored"]), skipped=len(got["skipped"]))
            except tag_organize.OrganizeError as e:
                if not str(e).startswith(_UNDO_OK):
                    raise StoreFailed(str(e)) from e
                out["warning"] = str(e)
            except tag_chats.StoreError as e:
                raise StoreFailed(str(e)) from e
            except OSError as e:
                raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e
        _put_record(dict(rec, undone=True, undone_at=now))
        return out


# ---------------------------------------------------------------- 任务（/api/v1/tasks 用）

def _record_job(task_type: str, title: str, result: dict) -> str:
    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    record = {"type": task_type, "title": title, "state": "done", "stage": "done", "text": "做好了",
              "created_at": now, "updated_at": now, "done": True, "paused": False, "error": None, "result": result}

    def admit(table: dict) -> None:
        jobs.prune_finished(table, retention_seconds=RETENTION_SECONDS, max_completed=MAX_COMPLETED)
    jobs.REGISTRY.start(JOB_KIND, job_id, record, admit=admit)
    return job_id


TYPES = ("organize_plan", "organize_undo", "agent_name", "fold_digest")


def submit(task_type: str, params: dict) -> dict:
    """执行一件，登记成已结束的任务。返回 {job_id, result}。内容不对抛 PlanError，写不进去抛 StoreFailed。"""
    try:
        return _submit(task_type, params)
    except tag_chats.StoreError as e:
        raise StoreFailed(str(e)) from e
    except OSError as e:
        raise StoreFailed(f"读写文件出错：{e.strerror or e}") from e


def _submit(task_type: str, params: dict) -> dict:
    if task_type == "organize_plan":
        result = run_plan(params.get("op_id"), params.get("plan"), params.get("said") or "", params.get("paths"))
        title = f"整理：{result.get('action') or '没有执行'}"
    elif task_type == "organize_undo":
        result = run_undo(params.get("op_id"))
        title = "整理：撤销"
    elif task_type == "agent_name":
        from core import agent_profile
        try:
            result = {"name": agent_profile.set_name(params.get("name"))}
        except agent_profile.ProfileError as e:
            if agent_profile.clean_name(params.get("name")) and _store_trouble(str(e)):
                raise StoreFailed(str(e)) from e
            raise PlanError(str(e)) from e
        title = "改名字"
    elif task_type == "fold_digest":
        from core import fold_digest
        try:
            result = fold_digest.accept_remote(params.get("digest"))
        except fold_digest.DigestError as e:
            if _store_trouble(str(e)):
                raise StoreFailed(str(e)) from e
            raise PlanError(str(e)) from e
        title = "折叠组综述"
    else:
        raise PlanError("不认识的任务类型")
    return {"job_id": _record_job(task_type, title, result), "result": result}


def progress_of(job: dict) -> dict:
    """任务详情里的 progress：PROGRESS_KEYS 这几项。"""
    return {k: job.get(k) for k in PROGRESS_KEYS}
