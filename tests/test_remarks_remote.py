"""手机交来的备注（remark_set）和智能体操作（agent_op）：幂等、冲突存手机的、撤销先到、日志不带正文、/api/v1/tasks 走通。"""
import json
import os
import re
import uuid

import pytest

from core import agent_ops, agent_remote, organize_remote, remarks, remarks_remote, tag_chats, tag_organize
from core.agent_ops import Operation
from core.api_v1 import app as api_app, task_params, tasks

HOST = {"Host": "127.0.0.1:8760"}
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
CLIP = "剪藏/20261109_clip.md"
TEXT = '---\ntitle: "T"\nsource: "S"\nurl: "https://e.com/a"\nclipped: 2026-11-09\n---\n\n# T\n\n- 来源：S\n\n## 正文\n\n不该出现在日志里的正文\n'


@pytest.fixture(autouse=True)
def _own_jobs(monkeypatch):
    monkeypatch.setattr(organize_remote, "_JOBS", {})


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "settings" / "settings.json"))
    sp = tmp_path / "Spark"
    (sp / "播客" / "某节目").mkdir(parents=True)
    (sp / "播客" / "某节目" / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {
        "e1": {"rank": 1, "ok": True, "entry": {"id": "e1", "title": "第一期", "publish_date": "20260110"},
               "note_relative_path": "notes/20260110 第一期.md"}}}, ensure_ascii=False), encoding="utf-8")
    (sp / "播客" / "某节目" / "notes").mkdir()
    (sp / "播客" / "某节目" / "notes" / "20260110 第一期.md").write_text("# 第一期\n", encoding="utf-8")
    (sp / "剪藏").mkdir()
    (sp / CLIP).write_text(TEXT, encoding="utf-8")
    return tmp_path


@pytest.fixture
def v1(lib):
    return api_app.create_app(api_app.LOCAL).test_client()


def submit(v1, kind, params):
    return v1.post("/tasks", json={"kind": kind, "params": params},
                   headers={**HOST, **V, "Idempotency-Key": uuid.uuid4().hex})


def item(note="一句话", base="", op="a" * 12, folder="播客/某节目", id_="e1"):
    return {"op_id": op, "target": {"kind": "item", "folder": folder, "id": id_}, "note": note, "base_note": base}


def conflicts():
    return json.load(open(remarks_remote.conflicts_path(), encoding="utf-8"))["items"]


# ---------------------------------------------------------------- remark_set

def test_写单集备注_返回applied和现在的备注(lib):
    got = remarks_remote.run(item())
    assert got == {"status": "applied", "cur": "一句话", "op_id": "a" * 12, "duplicate": False}
    assert remarks.get_item("播客/某节目", "e1") == "一句话"


def test_写来源备注(lib):
    got = remarks_remote.run({"op_id": "b" * 12, "target": {"kind": "source", "rel": "播客/某节目"}, "note": "节目备注",
                              "base_note": ""})
    assert got["status"] == "applied" and remarks.get_source("播客/某节目")["note"] == "节目备注"


def test_同一个op_id再交_不重复写_回第一次的结果(lib):
    remarks_remote.run(item())
    remarks.set_item("播客/某节目", "e1", "Mac 后来改的", "一句话")
    again = remarks_remote.run(item())
    assert again["duplicate"] is True and again["status"] == "applied" and again["cur"] == "一句话"
    assert remarks.get_item("播客/某节目", "e1") == "Mac 后来改的"


def test_内容一样_same(lib):
    remarks_remote.run(item())
    got = remarks_remote.run(item(op="c" * 12, base="别的"))
    assert got["status"] == "same" and got["cur"] == "一句话"


def test_冲突_服务端不动_手机的存下来(lib):
    remarks.set_item("播客/某节目", "e1", "Mac 写的", "")
    got = remarks_remote.run(item(note="手机写的", base="", op="d" * 12))
    assert got == {"status": "conflict", "cur": "Mac 写的", "op_id": "d" * 12, "duplicate": False}
    assert remarks.get_item("播客/某节目", "e1") == "Mac 写的"
    rec = conflicts()[-1]
    assert rec["phone_note"] == "手机写的" and rec["server_note"] == "Mac 写的" and rec["op_id"] == "d" * 12
    assert rec["target"] == {"kind": "item", "folder": "播客/某节目", "id": "e1"}


def test_冲突的重发也只存一份(lib):
    remarks.set_item("播客/某节目", "e1", "Mac 写的", "")
    remarks_remote.run(item(note="手机写的", op="d" * 12))
    remarks_remote.run(item(note="手机写的", op="d" * 12))
    assert len(conflicts()) == 1


def test_基于旧版本_备注清空也走冲突规则(lib):
    remarks.set_item("播客/某节目", "e1", "旧", "")
    assert remarks_remote.run(item(note="", base="旧", op="e" * 12))["status"] == "applied"
    assert remarks.get_item("播客/某节目", "e1") == ""


@pytest.mark.parametrize("bad", [
    {"op_id": "XYZ"}, {"op_id": "a" * 11}, {"target": "x"}, {"target": {"kind": "other"}},
    {"target": {"kind": "item", "folder": "播客/某节目"}}, {"target": {"kind": "item", "folder": "x", "id": "e", "z": 1}},
    {"target": {"kind": "source"}}, {"note": 5}, {"base_note": None}, {"note": "字" * 2001}])
def test_内容不对_PlanError(lib, bad):
    with pytest.raises(remarks_remote.PlanError):
        remarks_remote.run(dict(item(), **bad))


def test_文件夹或条目不存在_PlanError_不留记录(lib):
    with pytest.raises(remarks_remote.PlanError):
        remarks_remote.run(item(folder="播客/没有这个"))
    assert remarks_remote.get_record("a" * 12) is None


def test_保险箱里的路径不收(lib):
    with pytest.raises(remarks_remote.PlanError):
        remarks_remote.run({"op_id": "f" * 12, "target": {"kind": "source", "rel": "保险箱"}, "note": "x", "base_note": ""})


def test_记录只留结果不带备注原文以外的东西_日志没有正文(lib):
    remarks_remote.run(item())
    blob = open(remarks_remote.ops_path(), encoding="utf-8").read()
    assert "不该出现在日志里的正文" not in blob and "op_id" in blob


def test_记录上限2000条(lib, monkeypatch):
    monkeypatch.setattr(remarks_remote, "KEEP", 3)
    for i in range(5):
        remarks_remote.run(item(note=f"n{i}", base=f"n{i - 1}" if i else "", op=f"{i:012x}"))
    assert remarks_remote.get_record(f"{0:012x}") is None and remarks_remote.get_record(f"{4:012x}")


# ---------------------------------------------------------------- /api/v1/tasks

def test_注册表和白名单里有新类型():
    assert "remark_set" in tasks.ORGANIZE_KINDS and "agent_op" in tasks.ORGANIZE_KINDS
    assert task_params.allowed("remark_set") == {"op_id", "target", "note", "base_note"}
    assert task_params.allowed("agent_op") == {"op_id", "plan", "shas"}
    assert "remark_set" in tasks.submit_kinds() and "agent_op" in tasks.submit_kinds()


def test_任务接口_remark_set_走通_回结果(v1, lib):
    r = submit(v1, "remark_set", item())
    assert r.status_code == 202
    body = r.get_json()
    assert body["kind"] == "organize" and body["result"]["status"] == "applied" and body["result"]["cur"] == "一句话"
    assert re.fullmatch(r"[0-9a-f]{12}", body["id"])
    detail = v1.get(r.headers["Location"].replace(r.headers["Location"].split("/tasks")[0], ""), headers={**HOST, **V})
    assert detail.status_code == 200


def test_任务接口_冲突也是202_状态在结果里(v1, lib):
    remarks.set_item("播客/某节目", "e1", "Mac", "")
    r = submit(v1, "remark_set", item(note="手机", op="1" * 12))
    assert r.status_code == 202 and r.get_json()["result"]["status"] == "conflict"


def test_任务接口_内容不对回400(v1, lib):
    r = submit(v1, "remark_set", dict(item(), op_id="zz"))
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "invalid_request"


def test_任务接口_多余参数被拒绝(v1, lib):
    assert submit(v1, "remark_set", dict(item(), path="/etc/passwd")).status_code == 400


def test_任务接口_写不进去回503(v1, lib, monkeypatch):
    def boom(*a, **k):
        raise remarks_remote.StoreFailed("记录写不进去")
    monkeypatch.setattr(remarks_remote, "_put", boom)
    r = submit(v1, "remark_set", item(op="2" * 12))
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "store_unavailable"


# ---------------------------------------------------------------- agent_op

@pytest.fixture
def fake_op(lib):
    calls = []

    def validate(plan, ctx):
        return {"action": "fake_remote", "x": plan.get("x", 1)}

    def apply(plan, ctx):
        calls.append(plan)
        oid = agent_ops.record_op("fake_remote", plan, {"old": 1}, log_id=ctx["log_id"], now=ctx["now"])
        return {"op": oid, "changed": ["p"], "skipped": [], "warning": ""}

    def undo(rec, ctx):
        calls.append("undo")
        return {"restored": ["p"], "skipped": []}
    agent_ops.register(Operation(name="fake_remote", group="files", fields=("action", "x"), validate=validate,
                                 preview=lambda p, c: {}, apply=apply, undo=undo, needs_mac=True))
    yield calls
    agent_ops.unregister("fake_remote")


def test_agent_op_执行一次_重发不重复(fake_op):
    got = agent_remote.run_plan("a1" * 6, {"action": "fake_remote"})
    assert got["status"] == "applied" and got["changed"] == 1 and got["duplicate"] is False
    again = agent_remote.run_plan("a1" * 6, {"action": "fake_remote"})
    assert again["duplicate"] is True and fake_op == [{"action": "fake_remote", "x": 1}]


def test_agent_op_旧六项和没登记的不收(fake_op):
    for plan in ({"action": "add_tag", "tag": "a", "where": {}}, {"action": "nuke"}, "x", {}):
        with pytest.raises(organize_remote.PlanError):
            agent_remote.run_plan("b2" * 6, plan)


def test_agent_op_多余字段拒绝(fake_op):
    with pytest.raises(organize_remote.PlanError, match="不认识的字段：evil"):
        agent_remote.run_plan("b3" * 6, {"action": "fake_remote", "evil": 1})


def test_撤销能找到agent_op的执行(fake_op):
    agent_remote.run_plan("c1" * 6, {"action": "fake_remote"})
    got = organize_remote.run_undo("c1" * 6)
    assert got["status"] == "undone" and got["restored"] == 1 and fake_op[-1] == "undo"
    assert organize_remote.run_undo("c1" * 6)["status"] == "duplicate"


def test_撤销先到_后到的agent_op跳过(fake_op):
    assert organize_remote.run_undo("d1" * 6)["status"] == "not_found"
    got = agent_remote.run_plan("d1" * 6, {"action": "fake_remote"})
    assert got["status"] == "noop" and "撤销先到了" in got["warning"] and fake_op == []


def test_撤销先到_后到的organize_plan也跳过(fake_op, lib):
    organize_remote.run_undo("e1" * 6)
    got = organize_remote.run_plan("e1" * 6, {"action": "delete_rule", "rule": "aaaaaaaaaaaa"})
    assert got["status"] == "noop" and got["duplicate"] is True


def test_organize_undo仍先查旧表(lib):
    organize_remote.run_plan("f1" * 6, {"action": "fold", "id": "abcdefabcdef", "name": "组",
                                         "where": {"title_contains": "x"}})
    assert organize_remote.run_undo("f1" * 6)["status"] == "undone"


def test_任务接口_agent_op(v1, fake_op):
    r = submit(v1, "agent_op", {"op_id": "91" * 6, "plan": {"action": "fake_remote"}})
    assert r.status_code == 202 and r.get_json()["result"]["status"] == "applied"
    bad = submit(v1, "agent_op", {"op_id": "92" * 6, "plan": {"action": "nuke"}})
    assert bad.status_code == 400


def test_任务接口_organize_undo走agent表(v1, fake_op):
    submit(v1, "agent_op", {"op_id": "93" * 6, "plan": {"action": "fake_remote"}})
    r = submit(v1, "organize_undo", {"op_id": "93" * 6})
    assert r.status_code == 202 and r.get_json()["result"]["status"] == "undone"


def test_agent表日志不带文章正文(fake_op, lib):
    agent_remote.run_plan("95" * 6, {"action": "fake_remote"})
    assert "不该出现在日志里的正文" not in open(agent_remote.ops_path(), encoding="utf-8").read()
