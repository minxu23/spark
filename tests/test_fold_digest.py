"""折叠组综述（core/fold_digest.py）、智能体的名字（core/agent_profile.py）、手机交来的整理（core/organize_remote.py，
/api/v1/tasks 的 organize_plan、organize_undo、agent_name、fold_digest）和阅读页的几个接口、页面。
样例库的副本当笔记库，模型换成假的，不联网；设置目录由 conftest 指到临时目录。"""

import json
import re
import os
import shutil
import sys
import time
import uuid

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spark  # noqa: E402,F401  导入时各模块把自己的任务类型登记上
from core import agent_profile, cable_sync, fold_digest as fd, organize_remote, organize_rules as rules, tag_organize as org  # noqa: E402
from core.api_v1 import app as api_app, sandbox  # noqa: E402

FIXTURE = os.path.join(ROOT, "apps", "mobile-ios", "dev", "fixture-vault")
NOW = float(int(time.time()))
WHERE = {"folder": "信息跟进/Example Lab Blog"}
LAB = "信息跟进/Example Lab Blog/"
THERMO = LAB + "20261124_A Window Thermometer Made from Spare Parts.md"
BREAD = LAB + "20261117_Measuring Bread Rise with a Cheap Camera.md"
OPEN = LAB + "20261103_实验室开放日的五个问答.md"


@pytest.fixture(autouse=True)
def organize_jobs(monkeypatch):
    """organize 类的任务表每个用例从空开始，用完不留给别的测试文件（/api/v1/tasks 的列表测试要空表）。"""
    monkeypatch.setattr(organize_remote, "_JOBS", {})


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
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)


def mem(i, date="2026-11-01", title="", tldr=""):
    return {"id": f"信息/x/{i:03d}.md", "title": title or f"标题{i}", "date": date, "tldr": tldr or f"摘要{i}"}


REPLY = {"summary": ["第一段。", "第二段。"],
         "themes": [{"name": "测量", "items": [1, 2]}, {"name": "活动", "items": [3]}],
         "blurbs": {"1": "窗边记温度。", "2": "用相机量面包。", "3": "开放日问答。"}}


# ---------------------------------------------------------------- 提示词

def test_提示词的记号齐全_一次替换():
    for k in ("{group}", "{count}", "{shown}", "{first}", "{last}", "{items}"):
        assert PROMPT_HAS(k)
    ordered = fd._order([mem(1, "2026-11-01"), mem(2, "2026-11-03"), mem(3, "2026-11-03")])
    prompt, shown = fd.build_prompt("组名{items}", ordered)
    assert [m["id"] for m in shown] == ["信息/x/002.md", "信息/x/003.md", "信息/x/001.md"], "从新到旧，同一天按路径"
    assert "这一组叫「组名{items}」" in prompt, "组名里的记号不再被替换"
    assert "[1]｜2026-11-03｜标题2\n摘要：摘要2" in prompt
    assert "日期从 2026-11-01 到 2026-11-03" in prompt and "共 3 篇" in prompt


def PROMPT_HAS(k):
    return k in fd.PROMPT


def test_输入超长只给前面几篇_其余进其他用摘要(monkeypatch):
    monkeypatch.setattr(fd, "INPUT_MAX_CHARS", 60)
    ordered = fd._order([mem(i, f"2026-11-{i:02d}", tldr=f"第{i}篇讲的事") for i in range(1, 6)])
    shown, _items = fd.select(ordered)
    assert 1 <= len(shown) < 5
    got = fd.parse_reply(json.dumps({"summary": ["s"], "themes": [{"name": "甲", "items": list(range(1, 6))}],
                                     "blurbs": {}}), shown, ordered)
    assert got["themes"][-1]["name"] == "其他" and len(got["themes"][-1]["paths"]) == 5 - len(shown)
    assert got["blurbs"][ordered[-1]["id"]] == "第1篇讲的事"


def test_最多给模型60篇():
    ordered = fd._order([mem(i, f"2026-{1 + i % 12:02d}-01") for i in range(80)])
    shown, _ = fd.select(ordered)
    assert len(shown) == fd.MAX_ITEMS == 60


# ---------------------------------------------------------------- 解析、校验

def test_解析_漏掉的进其他_编号乱的丢掉_重复认第一次():
    ordered = [mem(i) for i in range(1, 6)]
    reply = {"summary": "第一段\n\n第二段",
             "themes": [{"name": "甲", "items": [1, "2", 2, 99, "x", True]}, {"name": "乙", "items": [2, 3]},
                        {"name": "空", "items": [77]}, {"name": "其他", "items": [4]}],
             "blurbs": {"1": "标题1：讲甲", 3: "讲丙" + "长" * 60, "9": "没有这篇"}}
    got = fd.parse_reply("```json\n" + json.dumps(reply, ensure_ascii=False) + "\n```", ordered, ordered)
    assert got["summary"] == ["第一段", "第二段"]
    assert got["themes"] == [{"name": "甲", "paths": ["信息/x/001.md", "信息/x/002.md"]},
                             {"name": "乙", "paths": ["信息/x/003.md"]},
                             {"name": "其他", "paths": ["信息/x/004.md", "信息/x/005.md"]}]
    assert got["blurbs"]["信息/x/001.md"] == "讲甲", "开头重复的标题去掉"
    assert len(got["blurbs"]["信息/x/003.md"]) == fd.BLURB_CHARS
    assert got["blurbs"]["信息/x/002.md"] == "摘要2", "没给的用摘要"


def test_主题太多_多出的进其他():
    ordered = [mem(i) for i in range(1, 9)]
    reply = {"summary": ["s"], "themes": [{"name": f"主题{i}", "items": [i]} for i in range(1, 9)], "blurbs": {}}
    got = fd.parse_reply(json.dumps(reply), ordered, ordered)
    assert len(got["themes"]) == fd.MAX_THEMES + 1 and got["themes"][-1] == {"name": "其他", "paths": ["信息/x/007.md", "信息/x/008.md"]}


@pytest.mark.parametrize("text, why", [
    ("不是 JSON", "不只是一个 JSON"),
    ("{坏的}", "解析不出来"),
    ('说明 {"summary": ["s"]}', "不只是"),
    ('{"summary": [], "themes": []}', "没写综述"),
    ('{"summary": ["  "]}', "没写综述"),
])
def test_解析_坏回复报原因(text, why):
    with pytest.raises(fd.DigestError, match=why):
        fd.parse_reply(text, [mem(1)], [mem(1)])


def test_读回的文件_路径不在成员里的丢掉_漏掉的进其他():
    d = fd.normalize({"rule_id": "0123456789ab", "members": ["b.md", "a.md", "c.md"], "summary": ["s"],
                      "themes": [{"name": "甲", "paths": ["a.md", "外面.md", "a.md"]}, {"name": "乙", "paths": ["外面2.md"]}],
                      "blurbs": {"a.md": "一句", "外面.md": "不要"}, "written_at": 5, "written_by": "iphone"})
    assert d["members"] == ["a.md", "b.md", "c.md"]
    assert d["themes"] == [{"name": "甲", "paths": ["a.md"]}, {"name": "其他", "paths": ["b.md", "c.md"]}]
    assert d["blurbs"] == {"a.md": "一句"} and d["written_by"] == "iphone"
    assert fd.normalize({"rule_id": "0123456789ab", "members": "a.md", "summary": ["s"]}) is None
    assert fd.normalize({"rule_id": "0123456789ab", "members": [], "summary": ["s"]}, "ffffffffffff") is None
    assert fd.normalize({"rule_id": "nothex", "members": [], "summary": ["s"]}) is None


def test_过期判断_成员集合变了才算():
    d = {"members": ["a.md", "b.md"]}
    assert not fd.is_stale(d, ["b.md", "a.md"])
    assert fd.is_stale(d, ["a.md"]) and fd.is_stale(d, ["a.md", "b.md", "c.md"]) and fd.is_stale(None, [])
    assert not fd.is_stale({"members": ["信息/é.md"]}, ["信息/é.md"]), "按 NFC 比"


# ---------------------------------------------------------------- 存取

def _digest(rid="0123456789ab", **kw):
    return dict({"version": 1, "rule_id": rid, "rule_name": "组", "members": ["a.md"], "summary": ["s"], "themes": [], "blurbs": {},
                 "written_at": 10, "written_by": "mac"}, **kw)


def test_存取_坏文件读成没有_写前挪开(lib):
    assert fd.load("0123456789ab", lib) is None
    fd.save(_digest(), lib)
    assert fd.load("0123456789ab", lib)["themes"] == [{"name": "其他", "paths": ["a.md"]}]
    p = fd.digest_path("0123456789ab", lib)
    assert p == os.path.join(lib, "Spark", ".fold-digests", "0123456789ab.json")
    with open(p, "w", encoding="utf-8") as f:
        f.write("{坏")
    assert fd.load("0123456789ab", lib) is None
    fd.save(_digest(), lib)
    aside = [n for n in os.listdir(os.path.dirname(p)) if ".bad-" in n]
    assert len(aside) == 1 and fd.load("0123456789ab", lib)


def test_版本更高_读成没有_不盖(lib):
    p = fd.digest_path("0123456789ab", lib)
    os.makedirs(os.path.dirname(p))
    with open(p, "w", encoding="utf-8") as f:
        json.dump(dict(_digest(), version=2), f)
    assert fd.load("0123456789ab", lib) is None
    with pytest.raises(fd.DigestError, match="更新版本"):
        fd.save(_digest(), lib)
    assert json.load(open(p, encoding="utf-8"))["version"] == 2


def test_文件名里的规则id要合规(lib):
    with pytest.raises(fd.DigestError):
        fd.digest_path("../x", lib)
    assert fd.load("../../x", lib) is None


# ---------------------------------------------------------------- 成员、生成

def test_成员按列表的归组算_第一条规则优先(lib):
    first = rules.add("开放日", {"title_contains": "开放日"}, lib, NOW)
    r = rules.add("实验室博客", WHERE, lib, NOW)
    got = fd.members(r["id"], lib)
    assert [m["id"] for m in got] == [THERMO, BREAD], "开放日那篇归第一条"
    assert got[0]["tldr"].startswith("一块旧开发板") and got[0]["date"] == "2026-11-24"
    assert [m["id"] for m in fd.members(first["id"], lib)] == [OPEN]
    assert fd.members("ffffffffffff", lib) == []


def test_生成_写文件_提示词带每篇(lib):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    ask = FakeAsk(REPLY)
    d = fd.generate(r["id"], lib, ask=ask, now=NOW)
    assert d["members"] == sorted([THERMO, BREAD, OPEN]) and d["written_by"] == "mac" and d["written_at"] == int(NOW)
    assert d["themes"][0] == {"name": "测量", "paths": [THERMO, BREAD]} and d["blurbs"][OPEN] == "开放日问答。"
    assert "这一组叫「实验室博客」" in ask.prompts[0] and "[1]｜2026-11-24｜A Window Thermometer" in ask.prompts[0]
    assert fd.load(r["id"], lib) == d and not fd.is_stale(d, [m["id"] for m in fd.members(r["id"], lib)])


@pytest.mark.parametrize("reply, why", [(RuntimeError("超时"), "模型没回上来"), ("胡说", "JSON")])
def test_生成失败不写文件(lib, reply, why):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    with pytest.raises(fd.DigestError, match=why):
        fd.generate(r["id"], lib, ask=FakeAsk(reply))
    assert not os.path.exists(fd.digest_path(r["id"], lib))


def test_生成_没规则_没文章_正在写(lib):
    with pytest.raises(fd.DigestError, match="没有这条"):
        fd.generate("0123456789ab", lib, ask=FakeAsk(REPLY))
    r = rules.add("没有文章", {"title_contains": "不会有这种标题"}, lib, NOW)
    with pytest.raises(fd.DigestError, match="没有文章"):
        fd.generate(r["id"], lib, ask=FakeAsk(REPLY))
    r2 = rules.add("实验室博客", WHERE, lib, NOW)
    fd._BUSY.add(r2["id"])
    try:
        with pytest.raises(fd.DigestBusy):
            fd.generate(r2["id"], lib, ask=FakeAsk(REPLY))
    finally:
        fd._BUSY.discard(r2["id"])


# ---------------------------------------------------------------- 智能体的名字

def test_名字_默认Spark_改名_不合格(lib):
    assert agent_profile.load_name(lib) == "Spark"
    assert agent_profile.set_name("  小   星 ", lib) == "小 星" and agent_profile.load_name(lib) == "小 星"
    with open(agent_profile.profile_path(lib), encoding="utf-8") as f:
        assert json.load(f) == {"version": 1, "name": "小 星"}
    for bad in ("", "   ", "一二三四五六七八九十一二三", None, 3, "a\x01b"):
        with pytest.raises(agent_profile.ProfileError):
            agent_profile.set_name(bad, lib)
    assert agent_profile.set_name("一二三四五六七八九十一二", lib) == "一二三四五六七八九十一二"


def test_名字_坏文件和不合格读成Spark_写前挪开(lib):
    p = agent_profile.profile_path(lib)
    with open(p, "w", encoding="utf-8") as f:
        f.write("不是 JSON")
    assert agent_profile.load_name(lib) == "Spark"
    agent_profile.set_name("小星", lib)
    assert [n for n in os.listdir(os.path.dirname(p)) if n.startswith(".agent.bad-")]
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "name": "x" * 13}, f)
    assert agent_profile.load_name(lib) == "Spark"
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"version": 9, "name": "小星"}, f)
    assert agent_profile.load_name(lib) == "Spark"


# ---------------------------------------------------------------- 阅读页的接口、页面

@pytest.fixture
def client(lib):
    from apps.read import server
    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_接口_取一组_生成_页面(client, lib, monkeypatch):
    assert client.get("/api/fold/nothex").status_code == 400
    assert client.get("/api/fold/0123456789ab").status_code == 404
    r = rules.add("实验室博客", WHERE, lib, NOW)
    got = client.get(f"/api/fold/{r['id']}").get_json()
    assert got["rule"]["name"] == "实验室博客" and got["agent"] == "Spark" and got["digest"] is None and got["stale"]
    assert [m["id"] for m in got["members"]] == [THERMO, BREAD, OPEN]
    assert got["members"][0]["url"].endswith(f"?fold={r['id']}") and got["members"][0]["read"] is False
    monkeypatch.setattr(fd, "default_ask", lambda: FakeAsk(REPLY))
    done = client.post(f"/api/fold/{r['id']}/digest").get_json()
    assert done["digest"]["summary"] == ["第一段。", "第二段。"] and done["stale"] is False
    monkeypatch.setattr(fd, "default_ask", lambda: FakeAsk("坏"))
    bad = client.post(f"/api/fold/{r['id']}/digest")
    assert bad.status_code == 400 and bad.get_json()["error"]
    page = client.get(f"/fold/{r['id']}").get_data(as_text=True)
    assert "fold.js" in page and "fold.css" in page and "实验室博客" in page and f"/api/fold/{r['id']}" in page
    assert client.get("/fold/0123456789ab").status_code == 404


def test_阅读页从综述页进来_顶上回到组名(client, lib):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    from urllib.parse import quote
    page = client.get(f"/f/{quote(THERMO)}?fold={r['id']}").get_data(as_text=True)
    assert "← 回到〈实验室博客〉" in page and f'href="/fold/{r["id"]}"' in page
    plain = client.get(f"/f/{quote(THERMO)}").get_data(as_text=True)
    assert "回到〈" not in plain and "fold.css" not in plain
    assert "回到〈" not in client.get(f"/f/{quote(THERMO)}?fold=ffffffffffff").get_data(as_text=True)


def test_接口_名字_对话页(client, lib):
    assert client.get("/api/agent").get_json() == {"name": "Spark", "default": "Spark", "max": 12}
    assert client.put("/api/agent", json={"name": "小星"}).get_json()["name"] == "小星"
    assert client.put("/api/agent", json={"name": ""}).status_code == 400
    assert client.put("/api/agent", data="x").status_code == 400
    page = client.get("/spark").get_data(as_text=True)
    assert "小星" in page and "spark.js" in page and 'data-base=""' in page
    # 关闭按钮：页面里有，默认 hidden，只有在 Mac 外壳里（有 sparkAgent）才由 spark.js 显示
    assert 'id="spark-close"' in page and 'aria-label="关闭"' in page
    # 顶栏：名字是菜单按钮（里面改名…），以前的对话是菜单（不再是下拉框），「清除这段」不单放在顶栏
    assert 'id="spark-name-btn"' in page and 'aria-haspopup="menu"' in page and "改名…" in page
    btn = re.search(r'<button[^>]*id="spark-name-btn"[^>]*>', page).group(0)
    assert 'aria-haspopup="menu"' in btn and 'aria-expanded="false"' in btn and 'aria-controls="spark-name-menu"' in btn
    assert 'id="spark-hist-menu"' in page and "<select" not in page and 'id="spark-clear"' not in page
    assert ">保存<" in page and ">取消<" in page and "算了" not in page
    assert client.put("/api/agent", json={"name": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403


# ---------------------------------------------------------------- 手机交来的整理（/api/v1/tasks）

HOST = {"Host": "127.0.0.1:8760"}
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}


@pytest.fixture
def v1(lib):
    return api_app.create_app(api_app.LOCAL).test_client()


def submit(v1, kind, params):
    return v1.post("/tasks", json={"kind": kind, "params": params},
                   headers={**HOST, **V, "Idempotency-Key": uuid.uuid4().hex})


def test_规则可以用指定id_要合规不重复(lib):
    r = rules.add("组", WHERE, lib, NOW, rule_id="abcdefabcdef")
    assert r["id"] == "abcdefabcdef" and rules.load(lib)[0]["id"] == "abcdefabcdef"
    with pytest.raises(rules.RulesError, match="同样 id"):
        rules.add("组2", {"folder": "剪藏"}, lib, NOW, rule_id="abcdefabcdef")
    for bad in ("ABCDEFABCDEF", "abc", 12):
        with pytest.raises(rules.RulesError, match="12 位"):
            rules.add("组3", {"folder": "论文"}, lib, NOW, rule_id=bad)


def test_手机交来折叠_用手机的id_同一个op只执行一次_撤销(v1, lib):
    plan = {"action": "fold", "name": "实验室博客", "where": WHERE, "id": "aaaaaaaaaaaa"}
    r = submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan, "said": "把实验室博客折起来"})
    assert r.status_code == 202, r.get_json()
    body = r.get_json()
    assert body["kind"] == "organize" and body["result"]["status"] == "applied" and body["result"]["rule"] == "aaaaaaaaaaaa"
    assert [x["id"] for x in rules.load(lib)] == ["aaaaaaaaaaaa"]
    detail = v1.get(f"/tasks/organize/{body['id']}", headers={**HOST, **V}).get_json()
    assert detail["done"] and detail["progress"]["result"]["status"] == "applied"
    again = submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan}).get_json()["result"]
    assert again["duplicate"] and len(rules.load(lib)) == 1
    same = submit(v1, "organize_plan", {"op_id": "222222222222", "plan": dict(plan, id="bbbbbbbbbbbb")}).get_json()["result"]
    assert same["status"] == "noop" and same["rule"] == "aaaaaaaaaaaa", "同样条件的已经有了：按成功算"
    assert submit(v1, "organize_undo", {"op_id": "222222222222"}).get_json()["result"]["status"] == "noop"
    assert len(rules.load(lib)) == 1, "noop 的撤销不动原来那条"
    undo = submit(v1, "organize_undo", {"op_id": "111111111111"}).get_json()["result"]
    assert undo["status"] == "undone" and rules.load(lib) == []
    assert submit(v1, "organize_undo", {"op_id": "111111111111"}).get_json()["result"]["status"] == "duplicate"


def test_手机交来合并_只改别名表_重复是noop_撤销还原(v1, lib):
    from core import tags
    plan = {"action": "merge", "src": ["志愿者"], "dst": "社区"}
    before = dict(tags.load(lib)["aliases"])
    got = submit(v1, "organize_plan", {"op_id": "555555555555", "plan": plan, "said": "合并"}).get_json()
    assert got["result"]["status"] == "applied" and got["result"]["action"] == "merge", got
    assert tags.load(lib)["aliases"].get("志愿者") == "社区"
    again = submit(v1, "organize_plan", {"op_id": "555555555555", "plan": plan}).get_json()["result"]
    assert again["duplicate"]
    same = submit(v1, "organize_plan", {"op_id": "666666666666", "plan": plan}).get_json()["result"]
    assert same["status"] == "noop", "别名已经设好：按成功算"
    assert submit(v1, "organize_undo", {"op_id": "666666666666"}).get_json()["result"]["status"] == "noop"
    assert tags.load(lib)["aliases"].get("志愿者") == "社区", "noop 的撤销不动别名"
    undo = submit(v1, "organize_undo", {"op_id": "555555555555"}).get_json()["result"]
    assert undo["status"] == "undone" and dict(tags.load(lib)["aliases"]) == before


def test_手机交来合并_src等于dst_不对(v1, lib):
    r = submit(v1, "organize_plan", {"op_id": "888888888888", "plan": {"action": "merge", "src": ["同名"], "dst": "同名"}})
    assert r.status_code == 400, r.get_json()


def test_手机交来删规则_已经没了按成功算(v1, lib):
    r = rules.add("组", WHERE, lib, NOW)
    got = submit(v1, "organize_plan", {"op_id": "333333333333", "plan": {"action": "delete_rule", "rule": r["id"]}}).get_json()
    assert got["result"]["status"] == "applied" and rules.load(lib) == []
    gone = submit(v1, "organize_plan", {"op_id": "444444444444", "plan": {"action": "delete_rule", "rule": r["id"]}}).get_json()
    assert gone["result"]["status"] == "noop"
    submit(v1, "organize_undo", {"op_id": "333333333333"})
    assert [x["id"] for x in rules.load(lib)] == [r["id"]], "撤销放回原来那条"


def test_手机交来加标签_没给paths就是全部_撤销只去掉真加上的(v1, lib):
    plan = {"action": "add_tag", "tag": "窗台实验", "where": WHERE}
    got = submit(v1, "organize_plan", {"op_id": "555555555555", "plan": plan}).get_json()["result"]
    assert got["status"] == "applied" and got["changed"] == 3
    lib_now = org._library(lib)
    assert all("窗台实验" in e["tags"] for e in lib_now["entries"] if e["path"].startswith(LAB))
    undo = submit(v1, "organize_undo", {"op_id": "555555555555"}).get_json()["result"]
    assert undo["status"] == "undone" and undo["restored"] == 3
    assert not any("窗台实验" in e["tags"] for e in org._library(lib)["entries"])


def test_撤销先到_之后交来的plan不执行(v1, lib):
    assert submit(v1, "organize_undo", {"op_id": "666666666666"}).get_json()["result"]["status"] == "not_found"
    plan = {"action": "fold", "name": "组", "where": WHERE, "id": "cccccccccccc"}
    got = submit(v1, "organize_plan", {"op_id": "666666666666", "plan": plan}).get_json()["result"]
    assert got["duplicate"] and rules.load(lib) == []


@pytest.mark.parametrize("params, why", [
    ({"op_id": "nothex", "plan": {"action": "fold", "name": "x", "where": WHERE, "id": "aaaaaaaaaaaa"}}, "op_id"),
    ({"op_id": "777777777777", "plan": {"action": "query", "where": WHERE}}, "只收"),
    ({"op_id": "777777777777", "plan": {"action": "fold", "name": "x", "where": WHERE}}, "规则 id"),
    ({"op_id": "777777777777", "plan": {"action": "fold", "name": "x", "where": {"has_tag": "y"}, "id": "aaaaaaaaaaaa"}}, "只能用"),
    ({"op_id": "777777777777", "plan": {"action": "add_tag", "tag": "x1", "where": WHERE, "id": "aaaaaaaaaaaa"}}, "不带 id"),
    ({"op_id": "777777777777", "plan": "x"}, "对象"),
])
def test_手机交来的plan不对回400(v1, lib, params, why):
    r = submit(v1, "organize_plan", params)
    assert r.status_code == 400 and why in r.get_json()["error"]["message"]
    assert organize_remote.get_record("777777777777") is None, "不对的不记，改好了还能交"


def test_白名单外的参数回400(v1, lib):
    r = submit(v1, "organize_plan", {"op_id": "888888888888", "plan": {}, "backend": "x"})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "unknown_param"


def test_手机改名_交综述(v1, lib):
    assert submit(v1, "agent_name", {"name": "小星"}).get_json()["result"] == {"name": "小星"}
    assert agent_profile.load_name(lib) == "小星"
    assert submit(v1, "agent_name", {"name": ""}).status_code == 400
    r = rules.add("实验室博客", WHERE, lib, NOW)
    d = _digest(r["id"], members=[THERMO], written_by="iphone", written_at=100)
    assert submit(v1, "fold_digest", {"digest": d}).get_json()["result"]["saved"] is True
    assert fd.load(r["id"], lib)["written_by"] == "iphone"
    older = submit(v1, "fold_digest", {"digest": dict(d, written_at=50)}).get_json()["result"]
    assert older == {"saved": False, "reason": "电脑上那份更新"}
    assert submit(v1, "fold_digest", {"digest": dict(d, written_by="mac")}).status_code == 400
    gone = submit(v1, "fold_digest", {"digest": _digest("ffffffffffff", written_by="ipad", written_at=9)}).get_json()["result"]
    assert gone["saved"] is False


# ---------------------------------------------------------------- 同步范围

def test_综述文件夹跟着同步给手机_读接口放行_写不放行(lib):
    rel = "Spark/.fold-digests/0123456789ab.json"
    assert cable_sync.is_synced_path(rel)
    assert sandbox.check_relative(rel, dot_file=True) == ["Spark", ".fold-digests", "0123456789ab.json"]
    with pytest.raises(Exception):
        sandbox.check_relative(rel)
    with pytest.raises(Exception):
        sandbox.check_relative("Spark/.obsidian/x.json", dot_file=True)
    with pytest.raises(Exception):
        sandbox.check_relative("Spark/.fold-digests/a/b.json", dot_file=True)
    fd.save(_digest(), lib)
    assert rel in [r for r, _src, _st in cable_sync.sync_files(lib)]


def test_摘要_没有tldr用小结一节_去掉元信息行():
    text = ("# 标题\n\n- 来源：Example Lab Blog\n- 发布时间：2026年11月17日\n\n## 小结\n\n**一句话**\n\n- 背景：甲。\n"
            "![图](a.png)\n\n## 原文\n\n正文")
    assert fd.tldr_of(text) == "一句话 - 背景：甲。"
    assert fd.tldr_of('---\ntldr: "文件头里的"\n---\n\n正文') == "文件头里的"
    assert fd.tldr_of("# 只有标题\n\n- 来源：x\n\n" + "字" * 500) == "字" * fd.TLDR_CHARS


def test_更新版本写的文件_手机交来回400不再重试(v1, lib):
    p = agent_profile.profile_path(lib)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"version": 9, "name": "x"}, f)
    r = submit(v1, "agent_name", {"name": "小星"})
    assert r.status_code == 400 and "更新版本" in r.get_json()["error"]["message"]


def test_节目成员_任一文件读过就算读过(client, lib, monkeypatch):
    r = rules.add("工作坊", {"folder": "Quiet Workshop"}, lib, NOW)
    got = client.get(f"/api/fold/{r['id']}").get_json()["members"]
    ep = next(m for m in got if m["id"] == "Quiet Workshop/notes/20261119 Episode 12 Keeping a Lab Notebook.md")
    assert ep["read"] is False and "files" not in ep
    from apps.read import server
    monkeypatch.setattr(server, "_read_paths", lambda: {"Spark/Quiet Workshop/transcripts/20261119_Episode 12 Keeping a Lab Notebook.md"})
    got = client.get(f"/api/fold/{r['id']}").get_json()["members"]
    assert next(m for m in got if m["id"] == ep["id"])["read"] is True


# ---------------------------------------------------------------- 第一轮审查（12-04）

def _post_raw(v1, body: str):
    return v1.post("/tasks", data=body, content_type="application/json",
                   headers={**HOST, **V, "Idempotency-Key": uuid.uuid4().hex})


@pytest.mark.parametrize("bad", ["1e999", "-1e999", "NaN", "Infinity", "-5", "9007199254740993", "true"])
def test_手机交来的综述_written_at不是合格的数回400(v1, lib, bad):
    r = rules.add("组", WHERE, lib, NOW)
    d = _digest(r["id"], written_by="iphone", written_at=1)
    body = json.dumps({"kind": "fold_digest", "params": {"digest": d}}).replace('"written_at": 1', f'"written_at": {bad}')
    resp = _post_raw(v1, body)
    assert resp.status_code == 400, resp.get_json()
    assert fd.load(r["id"], lib) is None


@pytest.mark.parametrize("bad", ["1e999", "NaN", "-1"])
def test_文件里written_at不合格_当没有综述_页面照常(client, lib, bad):
    r = rules.add("组", WHERE, lib, NOW)
    p = fd.digest_path(r["id"], lib)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write('{"version":1,"rule_id":"%s","members":["a.md"],"summary":["s"],"written_at":%s}' % (r["id"], bad))
    assert fd.load(r["id"], lib) is None
    resp = client.get(f"/api/fold/{r['id']}")
    assert resp.status_code == 200 and resp.get_json()["digest"] is None


def _break_rules_file(monkeypatch):
    from core import tag_chats
    real = tag_chats.update_store

    def broken(path, change):
        if path.endswith(".organize-rules.json"):
            raise tag_chats.StoreError(".organize-rules.json 写不进去：磁盘满")
        return real(path, change)
    monkeypatch.setattr(tag_chats, "update_store", broken)
    return real


def test_撤销时规则文件写不进去_回503_记录不算撤过_再交能撤(v1, lib, monkeypatch):
    from core import tag_chats
    plan = {"action": "fold", "name": "组", "where": WHERE, "id": "aaaaaaaaaaaa"}
    assert submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan}).get_json()["result"]["status"] == "applied"
    real = _break_rules_file(monkeypatch)
    u1 = submit(v1, "organize_undo", {"op_id": "111111111111"})
    assert u1.status_code == 503 and u1.get_json()["error"]["code"] == "store_unavailable"
    assert not organize_remote.get_record("111111111111")["undone"]
    monkeypatch.setattr(tag_chats, "update_store", real)
    u2 = submit(v1, "organize_undo", {"op_id": "111111111111"}).get_json()["result"]
    assert u2["status"] == "undone" and rules.load(lib) == []


def test_撤销时操作记录写不进去_回503不回500(v1, lib, monkeypatch):
    from core import tag_chats
    plan = {"action": "fold", "name": "组", "where": WHERE, "id": "aaaaaaaaaaaa"}
    submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan})

    def broken_mark(op_id, now):
        raise tag_chats.StoreError("tag-organize-log.json 写不进去：磁盘满")
    monkeypatch.setattr(org, "_mark_undone", broken_mark)
    r = submit(v1, "organize_undo", {"op_id": "111111111111"})
    assert r.status_code == 503 and not organize_remote.get_record("111111111111")["undone"]


@pytest.mark.parametrize("plan, check_gone", [
    ({"action": "fold", "name": "组", "where": WHERE, "id": "aaaaaaaaaaaa"}, lambda lib: rules.load(lib) == []),
    ({"action": "add_tag", "tag": "窗台实验", "where": WHERE},
     lambda lib: not any("窗台实验" in e["tags"] for e in org._library(lib)["entries"])),
], ids=["fold", "add_tag"])
def test_执行完记结果失败_重交拿到applied_之后能撤销(v1, lib, monkeypatch, plan, check_gone):
    real = organize_remote._put_record
    calls = []

    def fail_second(rec):   # 第一次是「执行中」，第二次是记结果：让第二次失败
        calls.append(rec)
        if len(calls) == 2:
            raise organize_remote.StoreFailed("记录写不进去")
        return real(rec)
    monkeypatch.setattr(organize_remote, "_put_record", fail_second)
    r1 = submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan})
    assert r1.status_code == 503
    monkeypatch.setattr(organize_remote, "_put_record", real)
    r2 = submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan}).get_json()["result"]
    assert r2["status"] == "applied" and r2["duplicate"]
    assert organize_remote.get_record("111111111111")["state"] == "done"
    u = submit(v1, "organize_undo", {"op_id": "111111111111"}).get_json()["result"]
    assert u["status"] == "undone" and check_gone(lib)


def test_执行中那条没执行成_重交再执行(v1, lib, monkeypatch):
    real = _break_rules_file(monkeypatch)
    plan = {"action": "fold", "name": "组", "where": WHERE, "id": "aaaaaaaaaaaa"}
    assert submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan}).status_code == 503
    from core import tag_chats
    monkeypatch.setattr(tag_chats, "update_store", real)
    r = submit(v1, "organize_plan", {"op_id": "111111111111", "plan": plan}).get_json()["result"]
    assert r["status"] == "applied" and [x["id"] for x in rules.load(lib)] == ["aaaaaaaaaaaa"]


def test_手机交来的综述_版本不是1回400_时间太靠后压到现在(v1, lib):
    r = rules.add("组", WHERE, lib, NOW)
    for v in (2, None, "1"):
        d = _digest(r["id"], written_by="iphone", written_at=100, version=v)
        assert submit(v1, "fold_digest", {"digest": d}).status_code == 400
    far = time.time() + 10 * 365 * 86400
    got = fd.accept_remote(_digest(r["id"], written_by="iphone", written_at=far), lib, now=NOW)
    assert got["saved"] and fd.load(r["id"], lib)["written_at"] == int(NOW)
    assert fd.accept_remote(_digest(r["id"], written_by="ipad", written_at=NOW + 1), lib, now=NOW)["saved"]


def test_综述文件夹只在Spark下面放行(lib):
    assert cable_sync.is_synced_path("Spark/.fold-digests/a.json")
    assert not cable_sync.is_synced_path("Spark/x/.fold-digests/a.json")
    os.makedirs(os.path.join(lib, "Spark", "信息跟进", ".fold-digests"))
    with open(os.path.join(lib, "Spark", "信息跟进", ".fold-digests", "a.json"), "w") as f:
        f.write("{}")
    assert not any(".fold-digests" in r for r, _s, _t in cable_sync.sync_files(lib))


@pytest.mark.parametrize("bad", ["小\u202e星", "小\u2066星", "小\u200b星", "\ufeff小星", "小\u200f星"])
def test_名字不许有双向控制符和零宽字符(lib, bad):
    assert agent_profile.clean_name(bad) == ""
    with pytest.raises(agent_profile.ProfileError):
        agent_profile.set_name(bad, lib)


# ---------------------------------------------------------------- 第二轮（12-04）：一句话的截断、标题的共同前缀

@pytest.mark.parametrize("text, want", [
    ("短的一句。", "短的一句。"),
    ("为远程办公打造的远程桌面方案，支持多屏和低延迟。适合设计师在家接入公司电脑使用，还能顺带录屏，后面还有很多很多字没有写完的部分",
     "为远程办公打造的远程桌面方案，支持多屏和低延迟。"),
    ("A remote desktop for designers. It streams several screens with low latency, records sessions, and much more here",
     "A remote desktop for designers."),
    ("版本 3.5 的新功能很多" + "字" * 60, ("版本 3.5 的新功能很多" + "字" * 60)[:59] + "…"),
    ("没有句末标点" + "长" * 70, ("没有句末标点" + "长" * 70)[:59] + "…"),
])
def test_一句话超长截到句末标点_没有就加省略号(text, want):
    got = fd.cut_blurb(text)
    assert got == want and len(got) <= fd.BLURB_CHARS == 60


def test_提示词要求一句话以句号结尾():
    assert "只写一句，以句号结尾，不超过 40 个字" in fd.PROMPT


@pytest.mark.parametrize("titles, want", [
    (["Investing in Linq", "Investing in Boltz", "Investing in Phantom", "How to Win Bots"], "Investing in "),
    (["Investing in Linq", "Investing in Boltz", "How to Win Bots", "Why AI Now"], ""),
    (["信息简报：面包发酵", "信息简报：卫星时钟", "信息简报：开放日"], "信息简报："),
    (["Investing in Linq", "Investing in Boltz"], ""),
    (["The Linq", "The Boltz", "The Phantom"], ""),
    (["Investing in", "Investing in", "Investing in"], ""),
])
def test_标题共同前缀(titles, want):
    assert fd.shared_prefix(titles) == want


def test_接口带prefix(client, lib):
    r = rules.add("实验室博客", WHERE, lib, NOW)
    assert client.get(f"/api/fold/{r['id']}").get_json()["prefix"] == ""
