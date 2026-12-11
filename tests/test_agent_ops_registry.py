"""操作注册表（core/agent_ops）和 core/tag_organize 的转发：旧六项不变、新操作按名字转发、操作记录带 op_name、老记录照旧撤销。"""
import json
import os
import re

import pytest

from core import agent_ops, organize_rules, tag_chats, tag_organize
from core.agent_ops import base
from core.agent_ops.base import OpError, Operation


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "v"))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "s" / "settings.json"))
    (tmp_path / "v" / "Spark" / "剪藏").mkdir(parents=True)
    return tmp_path


def _fake(name="fake_op", group="files", **kw):
    calls = []

    def validate(plan, ctx):
        return {"action": name, "x": plan.get("x", 1)}

    def preview(plan, ctx):
        calls.append(("preview", ctx))
        return {"ok": True, "action": name}

    def apply(plan, ctx):
        calls.append(("apply", ctx))
        oid = agent_ops.record_op(name, plan, {"old": "a", "new": "b"}, log_id=ctx["log_id"], now=ctx["now"])
        return {"op": oid, "changed": [], "skipped": [], "warning": ""}

    def undo(rec, ctx):
        calls.append(("undo", rec))
        return {"restored": ["x"], "skipped": []}
    op = Operation(name=name, group=group, fields=("action", "x"), validate=validate, preview=preview, apply=apply,
                   undo=undo, **kw)
    agent_ops.register(op)
    return op, calls


@pytest.fixture
def fake(env):
    op, calls = _fake()
    yield op, calls
    agent_ops.unregister("fake_op")


# ---------------------------------------------------------------- 登记

def test_旧六项登记_顺序和ACTIONS一致():
    assert agent_ops.names()[:6] == list(tag_organize.ACTIONS)
    assert tag_organize.ACTIONS == ("add_tag", "remove_tag", "merge", "query", "fold", "delete_rule")


def test_旧六项的分组():
    got = {n: agent_ops.get(n).group for n in tag_organize.ACTIONS}
    assert got == {"add_tag": "tags", "remove_tag": "tags", "merge": "tags", "query": "read", "fold": "rules",
                   "delete_rule": "rules"}
    assert all(agent_ops.get(n).legacy for n in tag_organize.ACTIONS)


def test_注册表里没有删除_清空_命令_联网_搬文章的操作():
    bad = ("purge", "shell", "fetch", "move_articles", "exec", "download", "trash", "unlink")
    for n in agent_ops.names():
        assert not any(w in n for w in bad), n
    assert [n for n in agent_ops.names() if "delete" in n] == ["delete_rule"]   # 只删一条折叠规则，不碰文章


@pytest.mark.parametrize("name", ["delete_articles", "purge_all", "shell", "fetch_url", "move_articles", "run_command",
                                  "download_pdf", "empty_trash"])
def test_不许登记危险名字(name):
    with pytest.raises(ValueError):
        agent_ops.register(Operation(name=name, group="files", fields=("action",), validate=None, preview=None, apply=None))


def test_不许重复登记(fake):
    with pytest.raises(ValueError):
        _fake()


def test_名字和分组要合格():
    for name, group in (("Bad", "files"), ("x y", "files"), ("ok_name", "nowhere")):
        with pytest.raises(ValueError):
            base.check_name(name, group)


def test_needs_mac默认False_只读操作可以登记在read组(env):
    op, _ = _fake("peek_section", "read", writes=False)
    try:
        assert op.needs_mac is False and agent_ops.get("peek_section").writes is False
        assert "peek_section" in agent_ops.names("read")
    finally:
        agent_ops.unregister("peek_section")


# ---------------------------------------------------------------- 校验

def test_新操作多余字段被拒绝_带字段名(fake):
    with pytest.raises(OpError, match="不认识的字段：y、z"):
        agent_ops.validated(fake[0], {"action": "fake_op", "y": 1, "z": 2})


def test_validate_plan按名字转发到注册表(fake):
    assert tag_organize.validate_plan({"action": "fake_op", "x": 5}) == {"action": "fake_op", "x": 5}
    with pytest.raises(tag_organize.OrganizeError, match="不认识的字段：evil"):
        tag_organize.validate_plan({"action": "fake_op", "evil": 1})


def test_没登记的动作仍是不认识的动作(env):
    with pytest.raises(tag_organize.OrganizeError, match="不认识的动作：nuke"):
        tag_organize.validate_plan({"action": "nuke"})


def test_旧六项的校验不变():
    with pytest.raises(tag_organize.OrganizeError, match="不认识的字段：zzz"):
        tag_organize.validate_plan({"action": "add_tag", "tag": "a", "where": {"types": ["clip"]}, "zzz": 1})
    assert tag_organize.validate_plan({"action": "merge", "src": ["a"], "dst": "b"})["action"] == "merge"


def test_新操作预览和执行拿到上下文(fake):
    _op, calls = fake
    tag_organize.preview({"action": "fake_op"}, {"root": "R", "index": {}})
    assert calls[0][0] == "preview" and calls[0][1]["lib"]["root"] == "R"
    got = tag_organize.apply_instruction({"action": "fake_op", "x": 2}, ["p"], now=1.0, log_id="a" * 32)
    ctx = calls[1][1]
    assert ctx["paths"] == ["p"] and ctx["log_id"] == "a" * 32 and ctx["now"] == 1.0
    assert got["op"] == "a" * 32


# ---------------------------------------------------------------- 操作记录

def test_新操作记录带op_name和data(fake):
    got = tag_organize.apply_instruction({"action": "fake_op"}, [], now=5.0)
    rec = tag_organize.get_op(got["op"])
    assert rec["op_name"] == "fake_op" and rec["action"] == "fake_op"
    assert rec["data"] == {"old": "a", "new": "b"} and rec["undone"] is False and rec["at"] == 5.0


def test_旧六项的新记录也带op_name(env):
    got = tag_organize.apply_instruction({"action": "fold", "name": "组", "where": {"title_contains": "x"}}, [])
    assert tag_organize.get_op(got["op"])["op_name"] == "fold"


def test_记录只留最近20条(fake):
    ids = [tag_organize.apply_instruction({"action": "fake_op"}, [])["op"] for _ in range(23)]
    assert tag_organize.LOG_KEEP == 20
    assert tag_organize.get_op(ids[0]) is None and tag_organize.get_op(ids[-1]) is not None
    data = tag_chats.read_store(tag_organize.log_path())[0]
    assert len(data["ops"]) == 20


def test_撤销记录超过512KB拒绝(fake):
    big = {"old": "字" * (base.UNDO_MAX_BYTES // 3 + 10)}
    with pytest.raises(OpError, match="改动太大，请缩小范围"):
        agent_ops.record_op("fake_op", {}, big)
    agent_ops.record_op("fake_op", {}, {"old": "字" * 1000})   # 小的可以


def test_撤销记录大小的边界():
    base.check_undo_size({"a": "x" * (base.UNDO_MAX_BYTES - 100)})
    with pytest.raises(OpError):
        base.check_undo_size({"a": "x" * base.UNDO_MAX_BYTES})


# ---------------------------------------------------------------- 撤销

def test_撤销按op_name交给注册表_第二次说已撤销过(fake):
    _op, calls = fake
    oid = tag_organize.apply_instruction({"action": "fake_op"}, [])["op"]
    assert tag_organize.undo_op(oid) == {"restored": ["x"], "skipped": []}
    assert calls[-1][0] == "undo"
    assert tag_organize.get_op(oid)["undone"] is True
    n = len(calls)
    with pytest.raises(tag_organize.OrganizeError, match="已经撤销过"):
        tag_organize.undo_op(oid)
    assert len(calls) == n


def test_不认识的op_name_能看到_不能撤销_说明原因(env):
    rec = {"id": "b" * 32, "at": 1.0, "action": "future_op", "op_name": "future_op", "instruction": {}, "data": {},
           "undone": False}
    tag_organize._log_op(rec)
    assert tag_organize.get_op("b" * 32)["op_name"] == "future_op"
    with pytest.raises(tag_organize.OrganizeError, match="这个版本不认识"):
        tag_organize.undo_op("b" * 32)
    assert tag_organize.get_op("b" * 32)["undone"] is False


def test_没有op_name的老记录走老撤销(env):
    got = tag_organize.apply_instruction({"action": "fold", "name": "组", "where": {"title_contains": "x"}}, [])
    p = tag_organize.log_path()
    data = json.load(open(p, encoding="utf-8"))
    for o in data["ops"]:
        o.pop("op_name", None)
    json.dump(data, open(p, "w", encoding="utf-8"))
    assert tag_organize.get_op(got["op"]).get("op_name") is None
    out = tag_organize.undo_op(got["op"])
    assert out["restored"] and organize_rules.load() == []


def test_旧六项记录带op_name照样走老撤销(env):
    got = tag_organize.apply_instruction({"action": "fold", "name": "组", "where": {"title_contains": "x"}}, [])
    assert tag_organize.undo_op(got["op"])["restored"]
    with pytest.raises(tag_organize.OrganizeError, match="已经撤销过"):
        tag_organize.undo_op(got["op"])


def test_撤销id写法不对和不存在_报错照旧(env):
    with pytest.raises(tag_organize.OrganizeError, match="写法不对"):
        tag_organize.undo_op("zz")
    with pytest.raises(tag_organize.OrganizeError, match="操作记录里没有这次了"):
        tag_organize.undo_op("c" * 32)


def test_公开函数名都还在():
    for n in ("validate_plan", "preview", "apply_instruction", "undo_op"):
        assert callable(getattr(tag_organize, n))
        assert callable(getattr(tag_organize, "_legacy_" + n))


# ---------------------------------------------------------------- S6 取数工具与对话里的取数轮

def _tool_lib(tmp_path, monkeypatch, n=0):
    import json as _json
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "v"))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "s" / "settings.json"))
    sp = tmp_path / "v" / "Spark"
    (sp / "剪藏").mkdir(parents=True)
    body = '---\ntitle: "文章甲"\nsource: "S"\nclipped: 2026-11-09\n---\n\n# 文章甲\n\n## 摘要\n\n' + "字" * 2000 + \
        "\n\n## 结论\n\n结论正文\n"
    (sp / "剪藏" / "20261109_a.md").write_text(body, encoding="utf-8")
    for i in range(n):
        (sp / "剪藏" / f"20260101_z{i:03d}.md").write_text(f'---\ntitle: "Z{i}"\nsource: "S"\nclipped: 2026-01-01\n---\n\n# Z{i}\n', encoding="utf-8")
    (sp / "保险箱").mkdir()
    (sp / "保险箱" / "x.md").write_text("---\ntitle: 密\n---\n\n## 摘要\n\n机密\n", encoding="utf-8")
    return str(tmp_path / "v")


def test_取数工具_名字登记且只读(tmp_path, monkeypatch):
    from core.agent_ops import tools
    assert set(tools.names()) == {"list_sources", "list_articles", "count", "list_tags", "read_front", "read_section", "read_note"}
    assert all(not tools.get(n).writes and tools.get(n).group == "read" for n in tools.names())
    assert not set(tools.names()) & set(agent_ops.names())      # 工具不是操作，不进撤销和执行


def test_read_section_只返回一节_上限1500_保险箱拒绝(tmp_path, monkeypatch):
    from core.agent_ops import tools
    root = _tool_lib(tmp_path, monkeypatch)
    ctx = {"root": root}
    r = tools.run("read_section", {"path": "剪藏/20261109_a.md", "heading": "摘要"}, ctx)
    assert r["raw"] and "结论正文" not in r["text"] and r["text"].count("字") <= 1500 and "太长" in r["text"]
    assert r["display"] == "读了《文章甲》的某节"
    r = tools.run("read_section", {"path": "剪藏/20261109_a.md", "heading": "不存在"}, ctx)
    assert "没有叫" in r["text"]
    r = tools.run("read_section", {"path": "保险箱/x.md", "heading": "摘要"}, ctx)
    assert "机密" not in r["text"] and "读不了" in r["text"]


def test_read_section_一轮最多5次(tmp_path, monkeypatch):
    from core.agent_ops import tools
    root = _tool_lib(tmp_path, monkeypatch)
    ctx = {"root": root}
    outs = [tools.run("read_section", {"path": "剪藏/20261109_a.md", "heading": "结论"}, ctx)["text"] for _ in range(6)]
    assert all("结论正文" in o for o in outs[:5]) and "最多读 5 节" in outs[5]


def test_列表工具_最多120条_给总数_不含保险箱(tmp_path, monkeypatch):
    from core.agent_ops import tools
    root = _tool_lib(tmp_path, monkeypatch, n=130)
    r = tools.run("list_articles", {"where": {"folder": "剪藏"}}, {"root": root})["text"]
    assert r.splitlines()[0] == "共 131 篇，只列前 120" and len(r.splitlines()) == 121 and "机密" not in r
    assert "命中 131 篇" == tools.run("count", {"where": {"folder": "剪藏"}}, {"root": root})["text"]
    assert "保险箱" not in tools.run("list_articles", {"where": {}}, {"root": root})["text"]


def test_read_front_每项最多300字_不给正文(tmp_path, monkeypatch):
    from core.agent_ops import tools
    root = _tool_lib(tmp_path, monkeypatch)
    p = tmp_path / "v" / "Spark" / "剪藏" / "20261109_a.md"
    p.write_text(p.read_text(encoding="utf-8").replace('source: "S"', 'source: "' + "长" * 500 + '"'), encoding="utf-8")
    r = tools.run("read_front", {"path": "剪藏/20261109_a.md"}, {"root": root})["text"]
    assert "长" * 301 not in r and "title: 文章甲" in r and "结论正文" not in r


def test_工具参数不对_返回说明不抛错(tmp_path, monkeypatch):
    from core.agent_ops import tools
    root = _tool_lib(tmp_path, monkeypatch)
    assert "没有" in tools.run("fetch_url", {}, {"root": root})["text"]
    assert "参数只能有" in tools.run("count", {"x": 1}, {"root": root})["text"]


def test_对话取数轮_原文不进存档_只显示读了某节(tmp_path, monkeypatch):
    from core import tag_chats
    root = _tool_lib(tmp_path, monkeypatch)
    seen = []
    replies = iter(['{"tools": [{"name": "read_section", "args": {"path": "剪藏/20261109_a.md", "heading": "结论"}}]}',
                    '{"reply": "结论讲了一件事。", "plans": []}'])

    def ask(prompt, **kw):
        seen.append(prompt)
        return next(replies)
    got = tag_organize.chat("文章甲的结论是什么", root=root, ask=ask, now=1000.0)
    assert len(seen) == 2 and "结论正文" in seen[1] and "结论正文" not in seen[0]
    msgs = got["messages"]
    assert msgs[1]["text"] == "读了《文章甲》的某节\n结论讲了一件事。"
    stored = open(tag_chats.chats_path(), encoding="utf-8").read()
    assert "结论正文" not in stored
    # 下一句的提示词里也没有原文
    nxt = []
    tag_organize.chat("再说一遍", chat_id=got["id"], root=root, now=1001.0,
                      ask=lambda p, **kw: nxt.append(p) or '{"reply": "好", "plans": []}')
    assert "结论正文" not in nxt[0]


def test_对话取数轮_最多3轮_带数据的提示词不超限(tmp_path, monkeypatch):
    root = _tool_lib(tmp_path, monkeypatch, n=130)
    prompts = []

    def ask(prompt, **kw):
        prompts.append(prompt)
        return '{"tools": [{"name": "list_articles", "args": {"where": {}}}]}'
    with pytest.raises(tag_organize.OrganizeError):
        tag_organize.chat("看看", root=root, ask=ask, now=1000.0)
    assert len(prompts) == 4          # 首问 + 3 轮数据后的再问；第 3 轮后还要数据就不采用
    hist = len("看看")
    data = len(prompts[-1]) - len(prompts[0])
    assert data < tag_organize.HISTORY_CHARS - hist + 300     # 三轮合计不超限（多出的是每轮的固定说明句）
    assert prompts[-1].count("你要的数据") == 3


def test_提示词写明新操作_取数工具_拒绝话术(tmp_path, monkeypatch):
    root = _tool_lib(tmp_path, monkeypatch)
    p = tag_organize.build_prompt([{"role": "user", "text": "hi"}], [], tag_organize._library(root), "2026-12-11")
    for w in ("set_note", "rename_source", "edit_front", "replace_text", "set_icon", "clear_icon", "read_section", "list_articles", "这个我做不了。",
              "暂时没有替代办法。", "不会存档"):
        assert w in p, w
    assert "move_articles" not in p


def test_list_articles_标出有备注的(tmp_path, monkeypatch):
    from core.agent_ops import tools
    root = _tool_lib(tmp_path, monkeypatch)
    p = tmp_path / "v" / "Spark" / "剪藏" / "20261109_a.md"
    p.write_text(p.read_text(encoding="utf-8").replace('clipped: 2026-11-09\n', 'clipped: 2026-11-09\nnote: "有一句"\n'), encoding="utf-8")
    assert "有备注" in tools.run("list_articles", {"where": {"folder": "剪藏"}}, {"root": root})["text"]
