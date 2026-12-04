"""折叠规则（core/organize_rules.py、core/tag_organize 的 fold / delete_rule、/read/api/organize/rules、/read/api/items 的 fold 字段）。
样例库的副本当笔记库，模型换成假的，不联网；设置目录由 conftest 指到临时目录。"""

import json
import os
import shutil
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import organize_rules as rules, tag_organize as org  # noqa: E402

FIXTURE = os.path.join(ROOT, "apps", "mobile-ios", "dev", "fixture-vault")
NOW = float(int(time.time()))
WHERE = {"folder": "信息跟进/Example Lab Blog"}


@pytest.fixture
def lib(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    shutil.copytree(FIXTURE, v)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    return str(v)


class FakeAsk:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def __call__(self, prompt, max_tokens=0, timeout=0):
        self.prompts.append(prompt)
        return json.dumps(self.replies.pop(0), ensure_ascii=False)


def plan_of(view, i=-1, j=0):
    return [m for m in view["messages"] if m["role"] == "assistant"][i]["plans"][j]


# ---------------------------------------------------------------- 存取

def test_存删放回_文件在笔记库的Spark下(lib):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    assert os.path.isfile(os.path.join(lib, "Spark", ".organize-rules.json"))
    assert [x["id"] for x in rules.load(lib)] == [r["id"]] and r["kind"] == "fold"
    with pytest.raises(rules.RulesError, match="条件一样"):
        rules.add("别的名字", WHERE, lib, NOW)
    assert rules.remove(r["id"], lib) == r and rules.load(lib) == []
    assert rules.remove(r["id"], lib) is None
    assert rules.restore(r, lib) and rules.load(lib) == [r]
    assert not rules.restore(r, lib), "已经在了不重复放"


def test_坏文件读当空的_写时挪开不删(lib):
    p = rules.rules_path(lib)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{not json")
    assert rules.load(lib) == []
    rules.add("组", WHERE, lib, NOW)
    aside = [n for n in os.listdir(os.path.dirname(p)) if n.startswith(".organize-rules.bad-")]
    assert len(aside) == 1 and len(rules.load(lib)) == 1


def test_条件只许列表行上就有的几种_组名必填():
    with pytest.raises(rules.RulesError, match="只能用"):
        rules.check_where({"has_tag": "x"})
    with pytest.raises(rules.RulesError, match="要有条件"):
        rules.check_where({})
    with pytest.raises(rules.RulesError, match="组名"):
        rules.check_name("  ")
    assert rules.check_name(" a16z   投资短讯 ") == "a16z 投资短讯"


def test_列表行按规则归组_第一条优先_没规则不动(lib):
    items = [{"id": "信息/a16z/20261118_Investing in Linq.md", "title": "Investing in Linq", "show": "a16z",
              "origin": "https://www.a16z.news/p/investing-in-linq"},
             {"id": "信息/a16z/20261123_How to Win Bots.md", "title": "How to Win Bots", "show": "a16z", "origin": ""},
             {"id": "播客/a16z Podcast/notes/x.md", "title": "Investing in podcasts", "show": "a16z Podcast"}]
    assert rules.annotate([dict(i) for i in items], lib) == items
    first = rules.add("a16z 投资短讯", {"folder": "信息/a16z", "title_contains": "investing in"}, lib, NOW)
    rules.add("a16z 全部", {"source_contains": "a16z"}, lib, NOW)
    got = rules.annotate([dict(i) for i in items], lib)
    assert got[0]["fold"] == {"id": first["id"], "name": "a16z 投资短讯"}
    assert got[1]["fold"]["name"] == "a16z 全部" and got[2]["fold"]["name"] == "a16z 全部"
    assert rules.fold_of(rules.row_entry("信息/x/a.md", url="https://www.a16z.news/p/a"),
                         [dict(first, where={"domains": ["a16z.news"]})])["id"] == first["id"]


# ---------------------------------------------------------------- 指令

@pytest.mark.parametrize("raw, why", [
    ({"action": "fold", "where": WHERE}, "组名"),
    ({"action": "fold", "name": "x", "where": {}}, "没有筛选条件"),
    ({"action": "fold", "name": "x", "where": {"has_tag": "AI工具"}}, "只能用"),
    ({"action": "fold", "name": "x", "where": WHERE, "tag": "t"}, "不带"),
    ({"action": "delete_rule", "rule": "nothex"}, "规则 id"),
    ({"action": "add_tag", "tag": "x1", "where": WHERE, "name": "n"}, "不带 name"),
])
def test_规则指令校验不过给原因(raw, why):
    with pytest.raises(org.OrganizeError, match=why):
        org.validate_plan(raw)


def test_对话里说折叠_预览命中_执行存规则_撤销删掉(lib):
    ask = FakeAsk({"reply": "好的，折叠起来", "plans": [{"action": "fold", "name": "实验室博客", "where": WHERE}]})
    view = org.chat("把 Example Lab Blog 的都折叠起来", root=lib, ask=ask, now=NOW)
    p = plan_of(view)
    assert p["status"] == "pending" and p["preview"]["action"] == "fold" and p["preview"]["matched"] >= 1
    assert "已有的规则" in ask.prompts[0] and "（还没有）" in ask.prompts[0]
    got = org.apply_plan(view["id"], p["id"], [], lib, NOW)
    rid = got["result"]["rule"]
    assert [r["id"] for r in rules.load(lib)] == [rid] and got["result"]["op"]
    assert plan_of(got["chat"])["status"] == "applied"
    undone = org.undo_plan(view["id"], p["id"], lib, NOW)
    assert undone["result"]["restored"] == [rid] and rules.load(lib) == []


def test_删规则指令_规则带进提示词_撤销放回(lib):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    ask = FakeAsk({"reply": "删掉了", "plans": [{"action": "delete_rule", "rule": r["id"]}]})
    view = org.chat("不要折叠实验室博客了", root=lib, ask=ask, now=NOW)
    assert r["id"] in ask.prompts[0] and "实验室博客" in ask.prompts[0]
    p = plan_of(view)
    assert p["preview"]["name"] == "实验室博客"
    org.apply_plan(view["id"], p["id"], [], lib, NOW)
    assert rules.load(lib) == []
    org.undo_plan(view["id"], p["id"], lib, NOW)
    assert [x["id"] for x in rules.load(lib)] == [r["id"]]


def test_要删的规则已经没了_预览报错(lib):
    ask = FakeAsk({"reply": "删", "plans": [{"action": "delete_rule", "rule": "0123456789ab"}]})
    p = plan_of(org.chat("删掉那条", root=lib, ask=ask, now=NOW))
    assert "没有这条规则" in p["error"]


def test_提示词里的文件夹例子是新布局():
    assert '"信息/a16z"' in org.PROMPT and "信息跟进/a16z" not in org.PROMPT


# ---------------------------------------------------------------- 接口

@pytest.fixture
def client(lib):
    from apps.read import server
    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_规则接口_列出和删除(client, lib):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    got = client.get("/api/organize/rules").get_json()["rules"]
    assert got[0]["id"] == r["id"] and got[0]["conditions"]
    assert client.delete("/api/organize/rules/nothex").status_code == 400
    assert client.delete("/api/organize/rules/0123456789ab").status_code == 404
    assert client.delete(f"/api/organize/rules/{r['id']}").get_json()["ok"] and rules.load(lib) == []


def test_列表接口带fold字段_顺序不变(client, lib):
    before = client.get("/api/items?place=latest").get_json()["items"]
    rules.add("实验室博客", WHERE, lib, NOW)
    after = client.get("/api/items?place=latest").get_json()["items"]
    assert [i["id"] for i in after] == [i["id"] for i in before]
    folded = [i for i in after if i.get("fold")]
    assert folded and all(i["id"].startswith("信息跟进/Example Lab Blog/") for i in folded)
    assert all(i["fold"]["name"] == "实验室博客" for i in folded)


# ---------------------------------------------------------------- 第一轮审查（12-04）

def _write_rules(lib, rules_list):
    p = rules.rules_path(lib)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "rules": rules_list}, f, ensure_ascii=False)


@pytest.mark.parametrize("bad", [{"folder": 5}, {"domains": [1]}, {"source_contains": ["a"]},
                                 {"title_contains": None}, {"types": 3}])
def test_必修1_规则文件里条件的值写坏了_读时跳过_列表照常(lib, client, bad):
    good = {"id": "0123456789ab", "kind": "fold", "name": "好的", "where": WHERE, "created_at": NOW}
    _write_rules(lib, [{"id": "abcdefabcdef", "kind": "fold", "name": "坏的", "where": bad, "created_at": NOW}, good])
    assert [r["id"] for r in rules.load(lib)] == ["0123456789ab"]
    r = client.get("/api/items?place=latest")
    assert r.status_code == 200
    assert client.get("/api/organize/rules").status_code == 200
    assert rules.remove("abcdefabcdef", lib)["name"] == "坏的", "坏条目也能按 id 删掉"


def test_加注出错不让列表报错(lib, monkeypatch):
    rules.add("实验室博客", WHERE, lib, NOW)
    monkeypatch.setattr(rules, "fold_of", lambda *a: (_ for _ in ()).throw(TypeError("boom")))
    items = [{"id": "信息跟进/Example Lab Blog/a.md", "title": "A"}]
    assert rules.annotate(items, lib) == [{"id": "信息跟进/Example Lab Blog/a.md", "title": "A"}]


def test_删不存在的规则不写文件(lib):
    assert rules.remove("0123456789ab", lib) is None
    assert not os.path.exists(rules.rules_path(lib))


def test_应修3_预览和列表按同样的字段_剪藏按域名_订阅按文件夹名(lib, client):
    view = client.get("/api/items?place=clips").get_json()["items"]
    lib_ = org._library(lib)
    clip = next(e for e in lib_["entries"] if e["type"] == "clip" and e["host"])
    host = clip["host"][4:] if clip["host"].startswith("www.") else clip["host"]
    where = org.validate_plan({"action": "fold", "name": "按域名", "where": {"domains": [host], "types": ["clip"]}})["where"]
    want = {e["path"] for e in org._rule_rows(lib_, where)}
    rules.add("按域名", where, lib, NOW)
    got = {i["id"] for i in client.get("/api/items?place=clips").get_json()["items"] if i.get("fold")}
    assert want and got == want and len(view) >= len(got)
    # 订阅文章的来源名按文件夹算：「最新」和进到这个订阅文件夹里结果一样
    rules.add("实验室博客源", {"source_contains": "Example Lab Blog"}, lib, NOW)
    latest = {i["id"] for i in client.get("/api/items?place=latest").get_json()["items"]
              if (i.get("fold") or {}).get("name") == "实验室博客源"}
    inside = {i["id"] for i in client.get("/api/items?place=" + "信息跟进/Example Lab Blog").get_json()["items"]
              if (i.get("fold") or {}).get("name") == "实验室博客源"}
    assert latest and latest <= inside
