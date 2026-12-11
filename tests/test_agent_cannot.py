"""智能体「做不到」清单（core/agent_cannot）、对话里的接入、设置页的接口和页面。"""
import json
import os
import re

import pytest

from core import agent_cannot, tag_chats, tag_organize
from tests.test_reader import _client


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "settings" / "settings.json"))
    (tmp_path / "Spark" / "剪藏").mkdir(parents=True)
    return tmp_path


def _items():
    return json.load(open(agent_cannot.path(), encoding="utf-8"))["items"]


def test_记一条(env):
    x = agent_cannot.record("把所有文章翻译成英文", "没有翻译的操作", "你可以在阅读页用翻译", now=5.0)
    assert re.fullmatch(r"[0-9a-f]{12}", x["id"]) and x["count"] == 1 and x["at"] == 5.0
    assert _items() == [x] and json.load(open(agent_cannot.path(), encoding="utf-8"))["version"] == 1


def test_同一件事再记_次数加一(env):
    agent_cannot.record("把所有文章翻译成英文", "a")
    x = agent_cannot.record("把所有文章  翻译成英文\n", "b", "替代")
    assert x["count"] == 2 and x["why"] == "b" and x["alt"] == "替代" and len(_items()) == 1


def test_前60字一样算同一件事(env):
    head = "字" * 60
    agent_cannot.record(head + "甲")
    agent_cannot.record(head + "乙")
    assert len(_items()) == 1 and _items()[0]["count"] == 2


def test_字数上限(env):
    x = agent_cannot.record("问" * 500, "因" * 500, "替" * 500)
    assert len(x["ask"]) == 300 and len(x["why"]) == 120 and len(x["alt"]) == 120


def test_空的不记(env):
    assert agent_cannot.record("  \n ") is None and agent_cannot.record(None) is None


def test_最多200条_丢最旧的(env):
    for i in range(205):
        agent_cannot.record(f"事{i:04d}")
    items = _items()
    assert len(items) == 200 and items[0]["ask"] == "事0005" and items[-1]["ask"] == "事0204"


def test_删一条_清空(env):
    a = agent_cannot.record("甲")
    agent_cannot.record("乙")
    assert agent_cannot.remove(a["id"]) is True and agent_cannot.remove(a["id"]) is False
    assert agent_cannot.clear() == 1 and agent_cannot.load() == []
    with pytest.raises(agent_cannot.CannotError):
        agent_cannot.remove("../x")


def test_坏文件挪开再写(env):
    os.makedirs(os.path.dirname(agent_cannot.path()), exist_ok=True)
    open(agent_cannot.path(), "w").write("{坏")
    agent_cannot.record("甲")
    assert len(_items()) == 1


def test_文件是更新版本写的_不写_503(env):
    os.makedirs(os.path.dirname(agent_cannot.path()), exist_ok=True)
    json.dump({"version": 99, "items": []}, open(agent_cannot.path(), "w"))
    with pytest.raises(agent_cannot.CannotError) as e:
        agent_cannot.record("甲")
    assert e.value.status == 503


# ---------------------------------------------------------------- 对话接入

def _chat(env, answer, text="帮我把文章翻成英文"):
    return tag_organize.chat(text, root=str(env), ask=lambda p, **k: answer, now=1.0)


def test_模型说做不了_记下用户的话和原因(env):
    reply = "这个我做不了。我没有翻译文章的操作。暂时没有替代办法。"
    _chat(env, json.dumps({"reply": reply, "plans": []}, ensure_ascii=False))
    x = _items()[0]
    assert x["ask"] == "帮我把文章翻成英文" and x["why"] == "我没有翻译文章的操作。" and x["alt"] == "暂时没有替代办法。"


def test_指令动作没登记_记下(env):
    _chat(env, json.dumps({"reply": "好", "plans": [{"action": "translate"}]}, ensure_ascii=False))
    assert "不认识的动作" in _items()[0]["why"]


def test_普通对话不记(env):
    _chat(env, json.dumps({"reply": "你想整理哪些？", "plans": []}, ensure_ascii=False), "整理一下")
    assert not tag_chats.os.path.exists(agent_cannot.path()) or _items() == []


def test_清单写不进去_对话照常(env, monkeypatch):
    def boom(*a, **k):
        raise agent_cannot.CannotError("写不进去", 503)
    monkeypatch.setattr(agent_cannot, "record", boom)
    out = _chat(env, json.dumps({"reply": "这个我做不了。缺。没有。", "plans": []}, ensure_ascii=False))
    assert out["messages"][-1]["text"].startswith("这个我做不了")


def test_提示词带三句拒绝的写法(env):
    lib = tag_organize._library(str(env))
    p = tag_organize.build_prompt([{"role": "user", "text": "x"}], [], lib, "2026-12-11")
    for s in ("这个我做不了。", "暂时没有替代办法。", "不道歉", "不说「我是 AI」"):
        assert s in p


# ---------------------------------------------------------------- 接口和页面

def test_接口_列出_删一条_清空(env):
    c = _client()
    a = agent_cannot.record("甲", now=1.0)
    agent_cannot.record("乙", now=2.0)
    got = c.get("/read/api/agent/cannot").get_json()
    assert [x["ask"] for x in got["items"]] == ["乙", "甲"]
    assert c.delete(f"/read/api/agent/cannot/{a['id']}").get_json() == {"ok": True}
    assert c.delete(f"/read/api/agent/cannot/{a['id']}").status_code == 404
    assert c.delete("/read/api/agent/cannot/zz").status_code == 400
    assert c.delete("/read/api/agent/cannot").get_json() == {"ok": True, "removed": 1}
    assert c.get("/read/api/agent/cannot").get_json() == {"items": []}


def test_设置页有智能体一节():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "static", "settings.html"), encoding="utf-8").read()
    js = open(os.path.join(root, "static", "settings.js"), encoding="utf-8").read()
    assert 'id="h-agent"' in html and 'id="cannotList"' in html and 'id="cannotClear"' in html
    assert "/read/api/agent/cannot" in js


# ---------------------------------------------------------------- S6：话术规范与禁用动作的记录

@pytest.mark.parametrize("action", ["delete_articles", "purge_vault", "shell", "fetch_url", "move_articles", "run_script"])
def test_模型给了禁用动作_指令作废并记进清单(env, action):
    out = _chat(env, json.dumps({"reply": "好的", "plans": [{"action": action}]}, ensure_ascii=False))
    plan = out["messages"][-1]["plans"][0]
    assert plan["status"] == "invalid" and "不认识的动作" in plan["error"]
    assert "不认识的动作" in _items()[0]["why"] and _items()[0]["ask"] == "帮我把文章翻成英文"


def test_话术三句_缺什么和替代都记下(env):
    reply = "这个我做不了。我不能联网抓取网页。你可以在阅读页剪藏这个网址。"
    out = _chat(env, json.dumps({"reply": reply, "plans": []}, ensure_ascii=False))
    x = _items()[0]
    assert x["why"] == "我不能联网抓取网页。" and x["alt"] == "你可以在阅读页剪藏这个网址。"
    assert out["messages"][-1]["text"] == reply and out["messages"][-1]["plans"] == []


def test_说做不了但同时给了指令_不记(env):
    reply = "这个我做不了。缺。没有。"
    _chat(env, json.dumps({"reply": reply, "plans": [{"action": "query", "where": {}}]}, ensure_ascii=False))
    assert not os.path.exists(agent_cannot.path()) or _items() == []


def test_取数后说做不了_也记下(env):
    replies = iter(['{"tools": [{"name": "count", "args": {"where": {}}}]}',
                    json.dumps({"reply": "这个我做不了。缺。没有。", "plans": []}, ensure_ascii=False)])
    tag_organize.chat("帮我下载这些文章", root=str(env), ask=lambda p, **k: next(replies), now=1.0)
    assert _items()[0]["ask"] == "帮我下载这些文章"


def test_提示词不教模型用禁用动作(env):
    lib = tag_organize._library(str(env))
    p = tag_organize.build_prompt([{"role": "user", "text": "x"}], [], lib, "2026-12-11")
    assert "move_articles" not in p and "联网抓取" in p and "不道歉" in p
