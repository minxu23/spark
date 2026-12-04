"""手机整理用到的四种任务（organize_plan、organize_undo、agent_name、fold_digest）在 Shared/ServerTasks.swift 里的规矩。
用 tests/test_server_tasks_ios.py 的探针（swiftc 单独编 ServerQueue.swift、ServerTasks.swift）。

- 请求体：只带服务端收的参数；
- 解除配对后交回旧路（toHandBack）：这四种不交回 GitHub、发件箱，直接出队，记一笔「只在本机」（用户的话不进 Issue）；
- 结果分类：400 终结、503 store_unavailable 暂时性、202 成功（回包里 duplicate、noop 都算成功）；
- 任务页的名字：整理、改名、综述。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from swift_probe import needs_swiftc, swift_src  # noqa: E402
from test_server_tasks_ios import _probe, group  # noqa: E402,F401

pytestmark = needs_swiftc

PLAN = {"type": "organize_plan", "op_id": "0123456789ab", "plan": {"action": "add_tag", "tag": "投资", "where": {"folder": "信息/a16z"}},
        "said": "给 a16z 的加上投资", "paths": ["信息/a16z/a.md"]}


def test_四种任务的请求体(group):
    out = _probe().run({"bodies": [
        PLAN,
        {"type": "organize_undo", "op_id": "0123456789ab", "extra": 1},
        {"type": "agent_name", "name": "小星", "extra": 1},
        {"type": "fold_digest", "digest": {"version": 1, "rule_id": "0123456789ab"}, "extra": 1},
        {"type": "organize_plan", "op_id": "0123456789ab"},
        {"type": "fold_digest", "digest": "x"},
    ]})["bodies"]
    assert out[0] == {"kind": "organize_plan", "params": {k: v for k, v in PLAN.items() if k != "type"}}
    assert out[1] == {"kind": "organize_undo", "params": {"op_id": "0123456789ab"}}
    assert out[2] == {"kind": "agent_name", "params": {"name": "小星"}}
    assert out[3] == {"kind": "fold_digest", "params": {"digest": {"version": 1, "rule_id": "0123456789ab"}}}
    assert out[4:] == [None, None]


def test_解除配对后这四种不交回旧路_记成只在本机(group):
    rounds = _probe().run({"drain": [
        {"paired": True, "enqueue": [{"title": "整理：加标签", "task": PLAN},
                                     {"title": "改名", "task": {"type": "agent_name", "name": "小星"}},
                                     {"title": "链接", "task": {"type": "link", "url": "https://example.com/a"}}]},
        {"paired": False, "hand_back": True},
    ]})["drain"]
    plan_id, name_id, link_id = rounds[0]["enqueued"]
    assert rounds[1]["hand_back"] == [link_id], "只有链接交回旧路"
    left = [q["id"] for q in rounds[1]["queue"]]
    assert plan_id not in left and name_id not in left and link_id in left
    recs = {r["queueID"]: r for r in rounds[1]["records"]}
    assert recs[plan_id]["state"] == "local" and recs[plan_id]["failed"] == "解除了配对，没交给电脑" and recs[plan_id]["id"] == ""
    assert recs[name_id]["state"] == "local"
    assert "said" not in str(rounds[1]["hand_back"])


def test_结果分类_400拿掉_503重交_202成功(group):
    got = _probe().run({"step": [["http", 400, "bad_request"], ["http", 503, "store_unavailable"], ["http", 202]]})["step"]
    assert got == [["terminal", "none"], ["transient", "none"], ["success", "none"]]


def test_交成功时记下回包里的result_noop和duplicate也算成功(group):
    rounds = _probe().run({"drain": [
        {"paired": True, "enqueue": [{"title": "整理", "task": PLAN}],
         "replies": [{"do": "http", "status": 202,
                      "body": {"kind": "organize", "id": "j1", "result": {"status": "noop", "duplicate": True, "rule": ""}}}]},
    ]})["drain"]
    r = rounds[0]
    assert r["queue"] == [] and r["records"][0]["id"] == "j1" and r["records"][0]["failed"] is None
    assert r["seen"][0]["path"] == "/api/v1/tasks" and r["seen"][0]["body"]["kind"] == "organize_plan"
    src = swift_src("Shared/ServerTasks.swift")
    assert "result: acceptedResult(reply.body)" in src


def test_任务页的名字():
    src = swift_src("Shared/ServerTasks.swift")
    body = src[src.index("static func label(type: String, kind: String)"):]
    body = body[:body.index("default:")]
    assert 'case "organize_plan", "organize_undo", "organize": return "整理"' in body
    assert 'case "agent_name": return "改名"' in body and 'case "fold_digest": return "综述"' in body
