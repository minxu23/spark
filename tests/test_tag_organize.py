"""和智能体一起整理标签（core/tag_organize.py、core/tag_chats.py、/api/tags/organize/*）。
样例库的副本当笔记库（同 tests/test_review_topics.py），模型换成假的，不联网；设置目录由 conftest 指到临时目录。"""

import json
import os
import shutil
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import clips, tag_chats, tag_organize as org, tags  # noqa: E402

FIXTURE = os.path.join(ROOT, "apps", "mobile-ios", "dev", "fixture-vault")
CLIP = "剪藏/20261120_阳台堆肥两年笔记.md"
FEED_DOCS = "信息跟进/示例科技周刊/20261028_本地图书馆开始出借测量工具.md"
FEED_FRONT = "信息跟进/Example Lab Blog/20261124_A Window Thermometer Made from Spare Parts.md"
DAY = 86400.0
NOW = float(int(time.time()))   # 跟真的时钟一致：没传 now 的调用（取一段对话之类）也认得这些对话没超龄


@pytest.fixture
def lib(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    shutil.copytree(FIXTURE, v)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    # 样例库的 .tags.json 是手写的（没有 sources 键、末尾有换行）；真库里它只由 tags.update 写。
    # 先按 tags.update 的写法写一遍，后面的「逐字节回到原样」才有意义
    tags.update(str(v), lambda data: None)
    return str(v)


def spark(root, rel):
    return os.path.join(root, "Spark", *rel.split("/"))


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def snapshot(root):
    out = {}
    for d, _subs, files in os.walk(root):
        for n in files:
            p = os.path.join(d, n)
            out[os.path.relpath(p, root)] = read_bytes(p)
    return out


class FakeAsk:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def __call__(self, prompt, max_tokens=0, timeout=0):
        self.prompts.append(prompt)
        r = self.replies.pop(0)
        return r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)


def plan_of(view, i=-1, j=0):
    return [m for m in view["messages"] if m["role"] == "assistant"][i]["plans"][j]


# ---------------------------------------------------------------- 校验

@pytest.mark.parametrize("raw, why", [
    ({"action": "add_tag", "tag": "x1", "where": {"types": ["clip"]}, "foo": 1}, "不认识的字段"),
    ({"action": "add_tag", "tag": "x1", "where": {"body_contains": "a"}}, "不认识的条件"),
    ({"action": "add_tag", "tag": "x1", "where": {}}, "没有筛选条件"),
    ({"action": "remove_tag", "tag": "x1"}, "没有筛选条件"),
    ({"action": "move", "where": {"types": ["clip"]}}, "不认识的动作"),
    ({"action": "add_tag", "tag": "AI", "where": {"types": ["clip"]}}, "不能当标签"),
    ({"action": "add_tag", "tag": "x1", "where": {"types": ["book"]}}, "types"),
    ({"action": "add_tag", "tag": "x1", "where": {"domains": ["http://x.com/a"]}}, "域名写法不对"),
    ({"action": "add_tag", "tag": "x1", "where": {"date_from": "2026/1/1"}}, "YYYY-MM-DD"),
    ({"action": "add_tag", "tag": "x1", "where": {"folder": "../x"}}, "文件夹写法不对"),
    ({"action": "merge", "src": ["a1"], "dst": "b1", "where": {"types": ["clip"]}}, "merge 不带 where"),
    ({"action": "merge", "src": ["b1"], "dst": "b1"}, "只有 dst 自己"),
    ({"action": "query", "tag": "x1", "where": {}}, "query 不带 tag"),
    ("不是对象", "JSON 对象"),
])
def test_指令校验不过给原因(raw, why):
    with pytest.raises(org.OrganizeError, match=why):
        org.validate_plan(raw)


def test_指令校验_规范化():
    got = org.validate_plan({"action": "add_tag", "tag": " 𝕏 ", "where": {"domains": ["*.X.com", "twitter.com.", "x.com"],
                                                                         "folder": "Spark/信息跟进/a16z/"}})
    assert got == {"action": "add_tag", "tag": "𝕏", "where": {"domains": ["x.com", "twitter.com"], "folder": "信息跟进/a16z"},
                   "suggest": []}
    assert org.validate_plan({"action": "query"}) == {"action": "query", "where": {}}
    assert tags._name_ok("𝕏")


@pytest.mark.parametrize("text, why", [
    ("{坏 json}", "解析不出来"),
    ('好的，指令如下：{"reply": "x", "plans": []}', "不只是一个 JSON"),
    ('{"reply": "x", "plans": []}\n以上。', "不只是一个 JSON"),
    ('{"reply": "x", "plans": {"action": "query"}}', "不是列表"),
    ('{"reply": "", "plans": []}', "没给回复"),
    ("[1, 2]", "不只是一个 JSON"),
])
def test_模型回复解析不过就不采用(text, why):
    with pytest.raises(org.OrganizeError, match=why):
        org.parse_reply(text)


def test_模型回复_代码块可以_多余字段不采用_超过8条截掉():
    reply, plans, dropped = org.parse_reply('```json\n{"reply": "好", "plans": [], "run_shell": "rm -rf /"}\n```')
    assert (reply, plans, dropped) == ("好", [], 0)
    _r, plans, dropped = org.parse_reply(json.dumps({"reply": "x", "plans": [{"action": "query"}] * 10}))
    assert len(plans) == 8 and dropped == 2


# ---------------------------------------------------------------- 筛选

def entry(**kw):
    e = {"path": "剪藏/a.md", "title": "T", "date": "2026-11-01", "type": "clip", "source": "S", "url": "", "host": "",
         "folder": "剪藏", "tags": [], "store": "front", "own": [], "src_tags": [], "cats": []}
    e.update(kw)
    return e


def test_域名含子域且不误配():
    w = org.validate_plan({"action": "query", "where": {"domains": ["x.com", "twitter.com"]}})["where"]
    for host, hit in [("x.com", True), ("mobile.x.com", True), ("twitter.com", True), ("www.twitter.com", True),
                      ("notx.com", False), ("x.com.evil.io", False), ("nottwitter.com", False), ("", False)]:
        assert org._match(entry(host=host), w, {}) is hit, host


def test_条件组合是且():
    w = org.validate_plan({"action": "query", "where": {"types": ["clip"], "title_contains": "堆肥",
                                                        "date_from": "2026-11-01", "date_to": "2026-11-30",
                                                        "lacks_tag": "旧标签"}})["where"]
    assert org._match(entry(title="阳台堆肥", date="2026-11-20"), w, {})
    assert not org._match(entry(title="阳台堆肥", date="2026-12-01"), w, {})
    assert not org._match(entry(title="阳台堆肥", type="paper"), w, {})
    assert not org._match(entry(title="阳台堆肥", tags=["新标签"]), w, {"旧标签": "新标签"})   # 先过别名
    assert not org._match(entry(title="阳台", date="2026-11-20"), w, {})


# ---------------------------------------------------------------- 剪藏：只改 tags 行

def test_剪藏加新标签只改tags行_保留修改时间_记迁移记录_撤销逐字节(lib):
    full = spark(lib, CLIP)
    before = read_bytes(full)
    st = os.stat(full)
    instr = {"action": "add_tag", "tag": "𝕏", "where": {"title_contains": "阳台堆肥"}}
    pv = org.preview(org.validate_plan(instr), org._library(lib))
    assert [it["path"] for it in pv["items"]] == [CLIP] and pv["new_tag"] is True and pv["suggest"] == []
    got = org.apply_instruction(instr, [CLIP], lib)
    assert got["changed"] == [CLIP] and got["op"]
    after = read_bytes(full)
    old_lines, new_lines = before.decode().split("\n"), after.decode().split("\n")
    assert len(old_lines) == len(new_lines)
    diff = [(a, b) for a, b in zip(old_lines, new_lines) if a != b]
    assert len(diff) == 1 and diff[0][0].startswith("tags: ") and diff[0][1].endswith(', "𝕏"]')
    assert os.stat(full).st_mtime_ns == st.st_mtime_ns
    entry_ = clips.load_journal(lib)["rewritten"]["Spark/" + CLIP]
    assert entry_["after"] == org_sha(after) and org_sha(before) in entry_["before"]
    assert "𝕏" in tags.doc_tags(CLIP, lib)
    index_md = open(spark(lib, "剪藏/索引.md"), encoding="utf-8").read()
    assert "𝕏" not in index_md or "## 𝕏" not in index_md   # 一篇不成组；索引照规则重写
    org.undo_op(got["op"], lib)
    assert read_bytes(full) == before
    with pytest.raises(org.OrganizeError, match="撤销过了"):
        org.undo_op(got["op"], lib)


def test_改写后手机拿改之前那版做base交来的修改不算冲突(lib):
    from core import sync_apply
    full = spark(lib, CLIP)
    before = read_bytes(full)
    org.apply_instruction({"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}, [CLIP], lib)
    task = {"path": "Spark/" + CLIP, "base": org_sha(before), "content": before.decode() + "\n手机上加的一句\n"}
    assert sync_apply.same_version(os.path.realpath(lib), "Spark/" + CLIP, task, read_bytes(full))


def org_sha(b):
    import hashlib
    return hashlib.sha256(b).hexdigest()


def test_剪藏已有的标签不重复_别名也算(lib):
    full = spark(lib, CLIP)
    before = read_bytes(full)
    lb = org._library(lib)
    pv = org.preview(org.validate_plan({"action": "add_tag", "tag": "户外", "where": {"title_contains": "阳台堆肥"}}), lb)
    assert pv["items"] == [] and pv["unchanged"] == 1
    tags.set_alias("Outdoor", "户外", lib)
    got = org.apply_instruction({"action": "add_tag", "tag": "Outdoor", "where": {"title_contains": "阳台堆肥"}}, [CLIP], lib)
    assert got["changed"] == [] and read_bytes(full) == before


def test_剪藏没有tags行就在文件头末尾加一行_撤销去掉(lib):
    full = spark(lib, CLIP)
    text = read_bytes(full).decode()
    lines = text.split("\n")
    no_tags = "\n".join(ln for ln in lines if not ln.startswith("tags:"))
    with open(full, "w", encoding="utf-8") as f:
        f.write(no_tags)
    before = read_bytes(full)
    got = org.apply_instruction({"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}, [CLIP], lib)
    after = read_bytes(full).decode()
    head = after.split("\n---\n", 1)[0]
    assert head.endswith('\ntags: ["堆肥"]') and after.replace('\ntags: ["堆肥"]', "", 1).encode() == before
    org.undo_op(got["op"], lib)
    assert read_bytes(full) == before


# ---------------------------------------------------------------- 信息文章、播客：.tags.json

def _only_tags_line_changed(before: bytes, after: bytes):
    old, new = before.decode().split("\n"), after.decode().split("\n")
    diff = [(a, b) for a, b in zip(old, new) if a != b]
    assert len(old) == len(new) and len(diff) == 1 and diff[0][0].startswith("tags: "), diff
    return diff[0][1]


def test_文件头有tags的信息文章改tags行_加去撤销逐字节(lib):
    tj = os.path.join(lib, "Spark", ".tags.json")
    before_tj = read_bytes(tj)
    full = spark(lib, FEED_FRONT)
    before = read_bytes(full)
    mtime = os.stat(full).st_mtime_ns
    folder = os.path.dirname(full)
    instr = {"action": "add_tag", "tag": "温度计", "where": {"types": ["track"], "title_contains": "Window Thermometer"}}
    pv = org.preview(org.validate_plan(instr), org._library(lib))
    assert [it["path"] for it in pv["items"]] == [FEED_FRONT] and pv["skipped"] == []
    got = org.apply_instruction(instr, [FEED_FRONT], lib)
    assert got["changed"] == [FEED_FRONT]
    assert _only_tags_line_changed(before, read_bytes(full)) == 'tags: ["测量", "传感器", "动手做", "温度计"]'
    assert os.stat(full).st_mtime_ns == mtime
    assert clips._journal_folder("Spark/" + FEED_FRONT) == clips.CLIPS_DIR
    assert clips.load_journal(lib, clips.CLIPS_DIR)["rewritten"]["Spark/" + FEED_FRONT]["after"] == org_sha(read_bytes(full))
    assert not os.path.exists(os.path.join(folder, clips.INDEX_NAME))   # 信息文章文件夹不生成索引
    assert read_bytes(tj) == before_tj                                  # 不记进 .tags.json
    item = next(it for it in tags.all_items(lib) if it["path"] == FEED_FRONT)
    assert "温度计" in item["tags"]                                     # 读的一方认得（缓存没把旧的给回来）
    org.undo_op(got["op"], lib)
    assert read_bytes(full) == before
    assert "温度计" not in next(it for it in tags.all_items(lib) if it["path"] == FEED_FRONT)["tags"]

    got = org.apply_instruction({"action": "remove_tag", "tag": "传感器", "where": {"title_contains": "Window Thermometer"}},
                                [FEED_FRONT], lib)
    assert got["changed"] == [FEED_FRONT]
    assert _only_tags_line_changed(before, read_bytes(full)) == 'tags: ["测量", "动手做"]'
    org.undo_op(got["op"], lib)
    assert read_bytes(full) == before and read_bytes(tj) == before_tj


def test_文件头没有tags的信息文章进tagsjson_不加tags行_撤销逐字节(lib):
    tj = os.path.join(lib, "Spark", ".tags.json")
    full_front = spark(lib, FEED_FRONT)   # 把这篇的标签改成空的「tags: []」：读的时候查 .tags.json，所以也记在那里
    with open(full_front, "w", encoding="utf-8") as f:
        f.write(read_bytes(full_front).decode().replace('tags: ["测量", "传感器", "动手做"]', "tags: []"))
    before_tj = read_bytes(tj)
    before_files = {p: read_bytes(spark(lib, p)) for p in (FEED_DOCS, FEED_FRONT)}
    instr = {"action": "add_tag", "tag": "测量工具", "where": {"types": ["track"]}}
    pv = org.preview(org.validate_plan(instr), org._library(lib))
    paths = [it["path"] for it in pv["items"]]
    assert FEED_DOCS in paths and FEED_FRONT in paths
    got = org.apply_instruction(instr, paths, lib)
    assert {FEED_DOCS, FEED_FRONT} <= set(got["changed"])
    docs = tags.load(lib)["docs"]
    assert docs[FEED_DOCS][-1] == "测量工具" and docs[FEED_FRONT] == ["测量工具"]
    assert {p: read_bytes(spark(lib, p)) for p in before_files} == before_files   # 原文件没动，没加 tags 行
    org.undo_op(got["op"], lib)
    assert read_bytes(tj) == before_tj


def test_没有记过标签的一期加标签新建键_撤销去掉键(lib):
    tj = os.path.join(lib, "Spark", ".tags.json")
    data = json.loads(read_bytes(tj))
    data["docs"].pop(FEED_DOCS)
    with open(tj, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=1))
    before = read_bytes(tj)
    got = org.apply_instruction({"action": "add_tag", "tag": "测量工具", "where": {"title_contains": "出借测量工具"}},
                                [FEED_DOCS], lib)
    assert tags.load(lib)["docs"][FEED_DOCS] == ["测量工具"]
    org.undo_op(got["op"], lib)
    assert read_bytes(tj) == before


def test_去标签遇到来源规则给的跳过(lib):
    tags.set_source("Quiet Workshop", "安静工坊", lib)
    tj = os.path.join(lib, "Spark", ".tags.json")
    before = read_bytes(tj)
    instr = {"action": "remove_tag", "tag": "安静工坊", "where": {"folder": "Quiet Workshop"}}
    pv = org.preview(org.validate_plan(instr), org._library(lib))
    assert pv["items"] == [] and pv["skipped"] and all(s["reason"] == org.SOURCE_RULE_REASON for s in pv["skipped"])
    got = org.apply_instruction(instr, [s["path"] for s in pv["skipped"]], lib)
    assert got["changed"] == [] and got["op"] == "" and read_bytes(tj) == before


def test_去标签_自己记的去掉_撤销放回原位(lib):
    tj = os.path.join(lib, "Spark", ".tags.json")
    before = read_bytes(tj)
    instr = {"action": "remove_tag", "tag": "社区", "where": {"types": ["track"]}}
    got = org.apply_instruction(instr, [FEED_DOCS], lib)
    assert got["changed"] == [FEED_DOCS] and "社区" not in tags.load(lib)["docs"][FEED_DOCS]
    org.undo_op(got["op"], lib)
    assert read_bytes(tj) == before


def test_apply只认仍然命中的路径(lib):
    full = spark(lib, CLIP)
    other = "剪藏/20261118_城市夜跑的十年变化.md"
    before_other = read_bytes(spark(lib, other))
    got = org.apply_instruction({"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}},
                                [CLIP, other, "剪藏/不存在.md"], lib)
    assert got["changed"] == [CLIP]
    assert {s["path"] for s in got["skipped"]} == {other, "剪藏/不存在.md"}
    assert read_bytes(spark(lib, other)) == before_other
    assert "堆肥" in tags.doc_tags(CLIP, lib) and os.path.isfile(full)


def test_query不能执行(lib):
    with pytest.raises(org.OrganizeError, match="query"):
        org.apply_instruction({"action": "query", "where": {"types": ["clip"]}}, [CLIP], lib)


# ---------------------------------------------------------------- 合并

def test_多并一走set_alias_撤销逐字节(lib, monkeypatch):
    tj = os.path.join(lib, "Spark", ".tags.json")
    before = read_bytes(tj)
    calls = []
    real = tags.set_alias
    monkeypatch.setattr(tags, "set_alias", lambda s, d, root="": (calls.append((s, d)), real(s, d, root))[1])
    instr = {"action": "merge", "src": ["户外", "环保", "可持续"], "dst": "自然与环境"}
    lb = org._library(lib)
    pv = org.preview(org.validate_plan(instr), lb)
    assert pv["new_tag"] and [s["tag"] for s in pv["srcs"]] == ["户外", "环保", "可持续"]
    want_total = len({e["path"] for e in lb["entries"] if {"户外", "环保", "可持续"} & set(e["tags"])})
    assert pv["total"] == want_total and pv["srcs"][0]["count"] == lb["counts"]["户外"]
    got = org.apply_instruction(instr, [], lib)
    assert calls == [("户外", "自然与环境"), ("环保", "自然与环境"), ("可持续", "自然与环境")]
    assert all(tags.load(lib)["aliases"][s] == "自然与环境" for s in ("户外", "环保", "可持续"))
    org.undo_op(got["op"], lib)
    assert read_bytes(tj) == before


def test_多并一中途失败不留一半(lib, monkeypatch):
    tj = os.path.join(lib, "Spark", ".tags.json")
    before = read_bytes(tj)
    real = tags.set_alias
    n = [0]

    def flaky(s, d, root=""):
        n[0] += 1
        if n[0] == 2:
            raise tags.TagsError("模拟失败")
        return real(s, d, root)
    monkeypatch.setattr(tags, "set_alias", flaky)
    with pytest.raises(org.OrganizeError, match="撤回"):
        org.apply_instruction({"action": "merge", "src": ["户外", "环保"], "dst": "自然与环境"}, [], lib)
    assert read_bytes(tj) == before


def test_合并的源不在库里拒绝(lib):
    with pytest.raises(org.OrganizeError, match="库里没有"):
        org.preview(org.validate_plan({"action": "merge", "src": ["根本没有的标签"], "dst": "户外"}), org._library(lib))


# ---------------------------------------------------------------- 相近标签

def test_相近标签推荐命中和不误报(lib):
    lb = org._library(lib)
    names = lambda t, m=(): [s["tag"] for s in org.similar_tags(t, lb, list(m))]   # noqa: E731
    assert names("数据 可视化")[0] == "数据可视化"         # 去掉空格后相等
    assert "数据可视化" in names("可视化")                 # 包含
    assert "动手做" in names("diy")                        # 别名写法也查（DIY → 动手做），不分大小写
    assert "测量" in names("测量学")
    assert names("𝕏") == [] and names("天文学") == [] and names("ml") == []
    assert names("天文学", ["户外", "库里没有"]) == ["户外"]   # 模型给的只认库里有的
    pv = org.preview(org.validate_plan({"action": "add_tag", "tag": "数据-可视化", "where": {"types": ["clip"]},
                                        "suggest": ["户外"]}), lb)
    assert pv["new_tag"] and [s["tag"] for s in pv["suggest"]][:2] == ["数据可视化", "户外"]
    assert pv["tag"] == "数据-可视化"   # 不自动替换用户写的标签


# ---------------------------------------------------------------- 对话

def test_多轮_第二轮基于第一轮摘要改条件(lib):
    ask = FakeAsk({"reply": "这些会加上 𝕏。", "plans": [{"action": "add_tag", "tag": "𝕏", "where": {"domains": ["example.com"]}}]},
                  {"reply": "论文去掉了。", "plans": [{"action": "add_tag", "tag": "𝕏",
                                                       "where": {"domains": ["example.com"], "types": ["clip", "track"]}}]})
    v1 = org.chat("给 example.com 来的打上 𝕏", root=lib, ask=ask, now=NOW)
    p1 = plan_of(v1)
    assert p1["status"] == "pending" and p1["preview"]["items"]
    v2 = org.chat("论文不要算进去", v1["id"], root=lib, ask=ask, now=NOW + 60)
    second = ask.prompts[1]
    assert "用户：给 example.com 来的打上 𝕏" in second and "智能体：这些会加上 𝕏。" in second
    assert "#1 [还没执行]" in second and '"domains": ["example.com"]' in second
    assert f"命中 {p1['preview']['matched']} 篇" in second and "例如：《" in second
    assert second.rstrip().endswith("用户：论文不要算进去")
    assert len([m for m in v2["messages"] if m["role"] == "assistant"]) == 2
    assert all(it["type"] != "paper" for it in plan_of(v2)["preview"]["items"])


def test_只有回复没有指令(lib):
    v = org.chat("整理一下", root=lib, ask=FakeAsk({"reply": "想整理哪一类？比如合并相近的标签。", "plans": []}), now=NOW)
    last = v["messages"][-1]
    assert last["text"].startswith("想整理哪一类") and last["plans"] == []


def test_一轮多条其中一条非法其余照常(lib):
    ask = FakeAsk({"reply": "给你三条。", "plans": [
        {"action": "query", "where": {"types": ["clip"]}},
        {"action": "add_tag", "tag": "x1", "where": {}},
        {"action": "merge", "src": ["户外"], "dst": "户外活动"}]})
    v = org.chat("看看", root=lib, ask=ask, now=NOW)
    plans = v["messages"][-1]["plans"]
    assert plans[0]["preview"]["action"] == "query" and plans[2]["preview"]["action"] == "merge"
    assert plans[1]["status"] == "invalid" and "没有筛选条件" in plans[1]["error"] and "preview" not in plans[1]


def test_query不写任何文件(lib, tmp_path):
    before = snapshot(lib)
    ask = FakeAsk({"reply": "有这些。", "plans": [{"action": "query", "where": {"domains": ["example.com"]}}]})
    v = org.chat("example.com 来的有多少篇", root=lib, ask=ask, now=NOW)
    pv = plan_of(v)["preview"]
    assert pv["matched"] > 0 and pv["items"]
    assert snapshot(lib) == before


def test_模型回的不是约定JSON_这一轮不记(lib):
    with pytest.raises(org.OrganizeError, match="不只是一个 JSON"):
        org.chat("整理一下", root=lib, ask=FakeAsk('好的 {"reply": "x"}'), now=NOW)
    assert tag_chats.list_chats(now=NOW) == []


def test_历史超限截掉最早的():
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "text": f"{i}" + "字" * 900} for i in range(30)]
    got = org.trim_history(msgs)
    assert len(got) <= org.HISTORY_MESSAGES and sum(len(m["text"]) for m in got) <= org.HISTORY_CHARS
    assert got[-1]["text"].startswith("29") and got[0]["text"] != msgs[0]["text"]
    one = org.trim_history([{"role": "user", "text": "长" * 5000}])
    assert len(one) == 1 and len(one[0]["text"]) == org.MESSAGE_CHARS


def test_旧对话的指令按现在重新筛(lib):
    ask = FakeAsk({"reply": "好。", "plans": [{"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}]})
    v = org.chat("给阳台堆肥那篇加堆肥", root=lib, ask=ask, now=NOW)
    assert [it["path"] for it in plan_of(v)["preview"]["items"]] == [CLIP]
    full = spark(lib, CLIP)   # 存下以后，笔记库里那篇被别处加上了这个标签
    text = read_bytes(full).decode().replace('tags: ["', 'tags: ["堆肥", "', 1)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)
    again = plan_of(org.view_chat(v["id"], lib))["preview"]
    assert again["items"] == [] and again["unchanged"] == 1


def test_对话里执行撤销不要改用(lib):
    ask = FakeAsk({"reply": "两条。", "plans": [
        {"action": "add_tag", "tag": "数据 可视化", "where": {"title_contains": "阳台堆肥"}},
        {"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}]})
    v = org.chat("加标签", root=lib, ask=ask, now=NOW)
    p0, p1 = plan_of(v, j=0), plan_of(v, j=1)
    assert p0["preview"]["suggest"][0]["tag"] == "数据可视化"
    v = org.use_tag(v["id"], p0["id"], "数据可视化", lib)["chat"]
    pv0 = plan_of(v, j=0)["preview"]
    assert pv0["tag"] == "数据可视化" and pv0["new_tag"] is False and pv0["suggest"] == []
    v = org.dismiss_plan(v["id"], p0["id"], lib)["chat"]
    assert plan_of(v, j=0)["status"] == "dismissed"
    before = read_bytes(spark(lib, CLIP))
    r = org.apply_plan(v["id"], p1["id"], [CLIP], lib)
    assert r["result"]["changed"] == [CLIP] and plan_of(r["chat"], j=1)["status"] == "applied"
    with pytest.raises(org.OrganizeError, match="执行过了"):
        org.apply_plan(v["id"], p1["id"], [CLIP], lib)
    r = org.undo_plan(v["id"], p1["id"], lib)
    assert plan_of(r["chat"], j=1)["status"] == "undone" and read_bytes(spark(lib, CLIP)) == before


# ---------------------------------------------------------------- 对话存放

def test_对话落盘往返(lib):
    v = org.chat("整理一下", root=lib, ask=FakeAsk({"reply": "整理什么？", "plans": []}), now=NOW)
    data = json.loads(read_bytes(tag_chats.chats_path()))
    assert data["version"] == 1 and data["chats"][0]["id"] == v["id"]
    assert [m["role"] for m in data["chats"][0]["messages"]] == ["user", "assistant"]
    assert not tag_chats.chats_path().startswith(lib)
    rows = tag_chats.list_chats(now=NOW)
    assert rows[0]["id"] == v["id"] and rows[0]["title"] == "整理一下" and rows[0]["messages"] == 2
    org.chat("合并相近的", v["id"], root=lib, ask=FakeAsk({"reply": "好。", "plans": []}), now=NOW + 5)
    assert len(tag_chats.get_chat(v["id"])["messages"]) == 4
    with pytest.raises(tag_chats.StoreError):
        tag_chats.get_chat("../x")


def _seed(*ages, last_purge=None):
    for age in ages:
        tag_chats.append_turn(None, f"{age} 天前", "好", [], now=NOW - age * DAY)
    if last_purge is not None:
        tag_chats.update_store(tag_chats.chats_path(), lambda d: d.update(last_purge=last_purge))


def test_满7天才清_只清超过7天的():
    _seed(1, 6.9, 8, 30, last_purge=NOW - 7 * DAY)
    rows = tag_chats.list_chats(now=NOW)
    assert sorted(r["title"] for r in rows) == ["1 天前", "6.9 天前"]
    assert json.loads(read_bytes(tag_chats.chats_path()))["last_purge"] == NOW


def test_未满7天不落盘清理_但超龄的读不到():
    _seed(1, 8, 30, last_purge=NOW - 6.9 * DAY)
    assert [r["title"] for r in tag_chats.list_chats(now=NOW)] == ["1 天前"]
    data = json.loads(read_bytes(tag_chats.chats_path()))
    assert data["last_purge"] == NOW - 6.9 * DAY and len(data["chats"]) == 3   # 文件里还在，等满 7 天再清


def test_第1天清过_第2天建的对话第9点5天取不到(lib):
    t0 = NOW - 20 * DAY
    tag_chats.update_store(tag_chats.chats_path(), lambda d: d.update(last_purge=t0 + 1 * DAY))
    cid = tag_chats.append_turn(None, "第 2 天", "好",
                                [{"id": "a" * 12, "instruction": {"action": "add_tag", "tag": "堆肥",
                                                                  "where": {"title_contains": "阳台堆肥"}},
                                  "status": "pending", "op": ""}], now=t0 + 2 * DAY)
    assert tag_chats.get_chat(cid, now=t0 + 8.9 * DAY) is not None
    at = t0 + 9.5 * DAY
    assert tag_chats.get_chat(cid, now=at) is None
    with pytest.raises(org.OrganizeError, match="找不到"):
        org.view_chat(cid, lib, now=at)
    with pytest.raises(org.OrganizeError, match="找不到"):
        org.apply_plan(cid, "a" * 12, [CLIP], lib, now=at)
    with pytest.raises(org.OrganizeError, match="找不到"):
        org.chat("再来", cid, root=lib, ask=FakeAsk({"reply": "x", "plans": []}), now=at)
    with pytest.raises(tag_chats.StoreError, match="找不到"):
        tag_chats.append_turn(cid, "再来", "x", [], now=at)


def test_手动清除一段和全部():
    _seed(1, 2, 3, last_purge=NOW)
    rows = tag_chats.list_chats(now=NOW)
    assert tag_chats.clear_chat(rows[0]["id"]) is True
    assert len(tag_chats.list_chats(now=NOW)) == 2 and os.path.isfile(tag_chats.chats_path())
    assert tag_chats.clear_all() == 2
    assert tag_chats.list_chats(now=NOW) == [] and os.path.isfile(tag_chats.chats_path())


def test_坏文件被挪开不删():
    p = tag_chats.chats_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{坏的")
    assert tag_chats.list_chats(now=NOW) == []
    bad = [n for n in os.listdir(os.path.dirname(p)) if n.startswith("tag-organize-chats.bad-")]
    assert len(bad) == 1 and read_bytes(os.path.join(os.path.dirname(p), bad[0])) == "{坏的".encode()
    assert json.loads(read_bytes(p))["chats"] == []


# ---------------------------------------------------------------- 接口

def test_接口往返(lib, monkeypatch):
    from apps.read import server
    ask = FakeAsk({"reply": "这篇会加上 𝕏。", "plans": [{"action": "add_tag", "tag": "𝕏", "where": {"title_contains": "阳台堆肥"}}]})
    monkeypatch.setattr(org, "default_ask", lambda: ask)
    c = server.app.test_client()
    before = read_bytes(spark(lib, CLIP))
    r = c.post("/api/tags/organize/chat", json={"text": "给阳台堆肥那篇打上 𝕏"})
    assert r.status_code == 200, r.get_json()
    view = r.get_json()
    p = plan_of(view)
    assert [it["path"] for it in p["preview"]["items"]] == [CLIP]
    assert c.get("/api/tags/organize/chats").get_json()["chats"][0]["id"] == view["id"]
    assert c.get(f"/api/tags/organize/chats/{view['id']}").get_json()["id"] == view["id"]
    assert c.get("/api/tags/organize/chats/not-an-id").status_code == 400
    r = c.post("/api/tags/organize/apply", json={"chat_id": view["id"], "plan_id": p["id"], "paths": [CLIP]})
    assert r.status_code == 200 and r.get_json()["result"]["changed"] == [CLIP]
    assert read_bytes(spark(lib, CLIP)) != before
    r = c.post("/api/tags/organize/undo", json={"chat_id": view["id"], "plan_id": p["id"]})
    assert r.status_code == 200 and read_bytes(spark(lib, CLIP)) == before
    assert c.post("/api/tags/organize/apply", json={"chat_id": view["id"]}).status_code == 400
    assert c.post("/api/tags/organize/clear", json={"chat_id": view["id"]}).get_json() == {"cleared": 1}
    assert c.post("/api/tags/organize/clear", json={"all": True}).get_json() == {"cleared": 0}
    bad = c.post("/api/tags/organize/chat", json={"text": "再来", "chat_id": view["id"]})
    assert bad.status_code == 400 and "找不到" in bad.get_json()["error"]


# ---------------------------------------------------------------- 手机拿改前那版交来：标签改动接回去

def _phone_save(rel, content, base, feed=False):
    from core import remote_tasks as rt
    task = {"type": "save", "path": "Spark/" + rel, "content": content, "base": base, "replace": True}
    return rt.save_file(rt.parse_task(task))


def _tags_of(path):
    return clips._tags(clips.frontmatter(read_bytes(path).decode()).get("tags"))


def test_停下以后迟到的一轮不记(lib, monkeypatch):
    """等模型时点了「停下」：模型后来回来，这一轮不记进对话；没停下的照常记。"""
    from core import tag_chats
    turn = "t-0123456789"

    class StopWhileAsking(FakeAsk):
        def __call__(self, prompt, max_tokens=0, timeout=0):
            assert org.stop_turn(turn)   # 模型还没回来时用户点了停下
            return super().__call__(prompt, max_tokens, timeout)

    ask = StopWhileAsking({"reply": "好的", "plans": []})
    with pytest.raises(org.OrganizeError, match="已停下"):
        org.chat("看看哪些没有标签", ask=ask, turn=turn)
    assert tag_chats.list_chats() == []
    # 记过的停下用掉就没了：同一个 turn 再发一次照常记
    view = org.chat("看看哪些没有标签", ask=FakeAsk({"reply": "好的", "plans": []}), turn=turn)
    assert [m["role"] for m in view["messages"]] == ["user", "assistant"]


def test_停下的写法和过期():
    assert not org.stop_turn("短") and not org.stop_turn("a/../b-123456") and not org.stop_turn(None)
    assert org.stop_turn("t-aaaaaaaaaa", now=1000)
    assert org.stop_turn("t-bbbbbbbbbb", now=1000 + org.STOP_KEEP_SECONDS + 1)   # 记新的时清掉过期的
    assert "t-aaaaaaaaaa" not in org._stopped and org._take_stopped("t-bbbbbbbbbb")


def test_接口_停下(lib):
    from apps.read import server
    c = server.app.test_client()
    assert c.post("/api/tags/organize/stop", json={"turn": "t-cccccccccc"}).get_json() == {"stopped": True}
    assert c.post("/api/tags/organize/stop", json={"turn": "x"}).status_code == 400
    assert c.post("/api/tags/organize/stop", json={}).status_code == 400
    assert c.post("/api/tags/organize/chat", json={"text": "hi", "turn": 5}).status_code == 400
    org._take_stopped("t-cccccccccc")


@pytest.fixture
def phone(lib, tmp_path, monkeypatch):
    from core import remote_tasks as rt
    monkeypatch.setattr(rt, "note_conflicts_dir", lambda: str(tmp_path / "conflicts"))
    return lib


MARK = "\n==手机上划的一条线==\n"


@pytest.mark.parametrize("rel, feed", [(CLIP, False), (FEED_FRONT, True)])
def test_加标签后手机交来划线_标签和划线都在_下一次不算冲突(phone, rel, feed):
    full = spark(phone, rel)
    s0 = read_bytes(full).decode()
    where = {"title_contains": "阳台堆肥"} if not feed else {"title_contains": "Window Thermometer"}
    org.apply_instruction({"action": "add_tag", "tag": "𝕏", "where": where}, [rel], phone)
    _phone_save(rel, s0 + MARK, org_sha(s0.encode()), feed)
    now = read_bytes(full).decode()
    assert "𝕏" in _tags_of(full) and now.endswith(MARK)
    assert now == org._apply_delta(s0, ["𝕏"], [], {}) + MARK      # 只有 tags 行跟手机那份不同
    # 手机下一次：拿它自己那份的指纹（没下回电脑这版）或电脑这版的指纹交来，都照收
    _phone_save(rel, s0 + MARK + "再划一条\n", org_sha((s0 + MARK).encode()), feed)
    assert read_bytes(full).decode().endswith("再划一条\n") and "𝕏" in _tags_of(full)
    cur = read_bytes(full)
    _phone_save(rel, cur.decode() + "第三条\n", org_sha(cur), feed)
    assert read_bytes(full).decode().endswith("第三条\n") and "𝕏" in _tags_of(full)
    assert not os.path.exists(os.path.join(os.path.dirname(os.path.dirname(phone)), "conflicts"))


def test_手机同时自己改了标签_两边的改动都在(phone):
    full = spark(phone, CLIP)
    s0 = read_bytes(full).decode()
    org.apply_instruction({"action": "add_tag", "tag": "𝕏", "where": {"title_contains": "阳台堆肥"}}, [CLIP], phone)
    org.apply_instruction({"action": "remove_tag", "tag": "健康", "where": {"title_contains": "阳台堆肥"}}, [CLIP], phone)
    mine = s0.replace('"户外", ', "").replace('"测量"]', '"测量", "手机标签"]') + MARK
    assert mine != s0 + MARK
    _phone_save(CLIP, mine, org_sha(s0.encode()))
    got = _tags_of(full)
    assert "𝕏" in got and "手机标签" in got and "户外" not in got and "健康" not in got
    assert read_bytes(full).decode().endswith(MARK)


def test_加了又撤销后手机交来_不多出标签(phone):
    full = spark(phone, CLIP)
    s0 = read_bytes(full).decode()
    got = org.apply_instruction({"action": "add_tag", "tag": "𝕏", "where": {"title_contains": "阳台堆肥"}}, [CLIP], phone)
    org.undo_op(got["op"], phone)
    _phone_save(CLIP, s0 + MARK, org_sha(s0.encode()))
    assert read_bytes(full).decode() == s0 + MARK


def test_连续两次整理后手机拿最早那版交来(phone):
    full = spark(phone, CLIP)
    s0 = read_bytes(full).decode()
    org.apply_instruction({"action": "add_tag", "tag": "𝕏", "where": {"title_contains": "阳台堆肥"}}, [CLIP], phone)
    org.apply_instruction({"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}, [CLIP], phone)
    expected = read_bytes(full).decode() + MARK
    _phone_save(CLIP, s0 + MARK, org_sha(s0.encode()))
    assert read_bytes(full).decode() == expected


def test_标签改写账按路径留_兼容平铺的旧格式(lib):
    os.makedirs(os.path.dirname(org.rewrites_path()), exist_ok=True)
    with open(org.rewrites_path(), "w", encoding="utf-8") as f:   # 上一版写的平铺格式
        json.dump({"version": 1, "entries": [{"path": "Spark/剪藏/a.md", "before": "h0", "after": "h1", "add": ["x"], "remove": []}]}, f)
    org._record_rewrites([("Spark/剪藏/b.md", "b0", "b1", {"add": ["y"], "remove": []})])
    data = json.loads(read_bytes(org.rewrites_path()))
    assert "entries" not in data and set(data["docs"]) == {"Spark/剪藏/a.md", "Spark/剪藏/b.md"}
    assert data["docs"]["Spark/剪藏/a.md"] == [{"before": "h0", "after": "h1", "add": ["x"], "remove": []}]
    assert not org.rewrites_path().startswith(lib)


def test_一次改的篇数超过旧的全局上限_每篇的记录都在_手机都能接回(phone):
    org._record_rewrites([(f"Spark/剪藏/假的{i}.md", f"a{i}", f"b{i}", {"add": ["x"], "remove": []}) for i in range(6000)])
    rels = [it["path"] for it in org.preview(org.validate_plan({"action": "query", "where": {"types": ["clip"]}}),
                                             org._library(phone))["items"]]
    olds = {r: read_bytes(spark(phone, r)).decode() for r in rels}
    got = org.apply_instruction({"action": "add_tag", "tag": "𝕏", "where": {"types": ["clip"]}}, rels, phone)
    assert sorted(got["changed"]) == sorted(rels)
    docs = json.loads(read_bytes(org.rewrites_path()))["docs"]
    assert len(docs) == 6000 + len(rels) and all(f"Spark/剪藏/假的{i}.md" in docs for i in (0, 2999, 5999))
    for r in rels:
        _phone_save(r, olds[r] + MARK, org_sha(olds[r].encode()))
        assert "𝕏" in _tags_of(spark(phone, r)) and read_bytes(spark(phone, r)).decode().endswith(MARK), r


def test_同一篇连续改25次只留最近20条_更早的版本不接也不报错(phone):
    full = spark(phone, CLIP)
    versions = [read_bytes(full).decode()]
    for i in range(1, 26):
        org.apply_instruction({"action": "add_tag", "tag": f"第{i}步", "where": {"title_contains": "阳台堆肥"}}, [CLIP], phone)
        versions.append(read_bytes(full).decode())
    docs = json.loads(read_bytes(org.rewrites_path()))["docs"]["Spark/" + CLIP]
    assert len(docs) == 20 and docs[0]["before"] == org_sha(versions[5].encode())
    # 最近 20 步以内的版本（第 10 步）交来：后面 15 步都接回
    snap = read_bytes(full)
    _phone_save(CLIP, versions[10] + MARK, org_sha(versions[10].encode()))
    assert read_bytes(full).decode() == versions[25] + MARK
    # 更早的版本（第 2 步）交来：找不到起点，不接、不报错，按手机那份写
    with open(full, "wb") as f:   # 换回电脑上第 25 步那版（迁移记录的 before 里一路记着第 0–24 步，同一版照认）
        f.write(snap)
    _phone_save(CLIP, versions[2] + MARK, org_sha(versions[2].encode()))
    assert read_bytes(full).decode() == versions[2] + MARK


def test_比对时发现被改过的这篇跳过_账里没有它(lib, monkeypatch):
    other = "剪藏/20261118_城市夜跑的十年变化.md"
    real = org._read_text

    def edited_after_read(full):
        text = real(full)
        if full.endswith("城市夜跑的十年变化.md"):   # 读完、比对之前，别处改了这篇
            with open(full, "a", encoding="utf-8") as f:
                f.write("别处加的一句\n")
        return text
    monkeypatch.setattr(org, "_read_text", edited_after_read)
    got = org.apply_instruction({"action": "add_tag", "tag": "𝕏", "where": {"types": ["clip"]}}, [CLIP, other], lib)
    assert got["changed"] == [CLIP]
    assert any(s["path"] == other and "又被改过" in s["reason"] for s in got["skipped"])
    docs = json.loads(read_bytes(org.rewrites_path()))["docs"]
    assert "Spark/" + CLIP in docs and "Spark/" + other not in docs
    assert "Spark/" + other not in clips.load_journal(lib)["rewritten"]
    assert read_bytes(spark(lib, other)).decode().endswith("别处加的一句\n")


# ---------------------------------------------------------------- 缓存认得出保留修改时间、字节数不变的改写

def test_保留修改时间且字节数不变的改写后_几处缓存读到新标签(lib, tmp_path):
    import sqlite3
    from apps.read import server
    from core import related_store, search_index as si
    from tools import migrate_times
    full = spark(lib, FEED_FRONT)
    vrel = "Spark/" + FEED_FRONT
    feed_dir = "Spark/" + os.path.dirname(FEED_FRONT)
    old = read_bytes(full).decode()
    new = old.replace('tags: ["测量", "传感器", "动手做"]', 'tags: ["测试", "传感器", "动手做"]')
    assert len(new.encode()) == len(old.encode()) and new != old
    idx = si.SearchIndex(str(tmp_path / "idx" / "s.sqlite"), lib)
    idx.refresh()
    # 先把各处缓存都读热
    assert tags._front_tags(lib, vrel)[0] == "测量"
    assert next(c for c in clips.load_clips(lib, feed_dir) if c["name"] in FEED_FRONT)["tags"][0] == "测量"
    assert 'tags: ["测量"' in server._head_cached(full)
    stamp0 = related_store.stamp(lib)
    st0 = os.stat(full)
    migrate_times._write_keep_times(full, new)
    st1 = os.stat(full)
    assert (st1.st_mtime_ns, st1.st_size) == (st0.st_mtime_ns, st0.st_size) and st1.st_ino != st0.st_ino   # 原子写换了 inode
    assert tags._front_tags(lib, vrel)[0] == "测试"
    assert next(c for c in clips.load_clips(lib, feed_dir) if c["name"] in FEED_FRONT)["tags"][0] == "测试"
    assert 'tags: ["测试"' in server._head_cached(full)
    assert related_store.stamp(lib) != stamp0
    idx.refresh()   # 整库刷新（不靠「刚保存的」记录）
    conn = sqlite3.connect(str(tmp_path / "idx" / "s.sqlite"))
    got = conn.execute("SELECT tags FROM docs WHERE path=?", (vrel,)).fetchone()[0]
    conn.close()
    idx.close()
    assert "测试" in got and "测量" not in got


# ---------------------------------------------------------------- 小修

def test_tags行写法不规矩就跳过不另加一行(lib):
    full = spark(lib, CLIP)
    text = read_bytes(full).decode()
    for odd in (" tags:", "tags :"):
        with open(full, "w", encoding="utf-8") as f:
            f.write(text.replace("\ntags:", "\n" + odd, 1))
        before = read_bytes(full)
        assert clips.frontmatter(before.decode()).get("tags")   # clips.frontmatter 认这一行
        pv = org.preview(org.validate_plan({"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}),
                         org._library(lib))
        assert pv["items"] == [] and "写法不规矩" in pv["skipped"][0]["reason"]
        got = org.apply_instruction({"action": "add_tag", "tag": "堆肥", "where": {"title_contains": "阳台堆肥"}}, [CLIP], lib)
        assert got["changed"] == [] and read_bytes(full) == before


def test_合并失败回滚只动自己改过的键(lib, monkeypatch):
    real = tags.set_alias
    n = [0]

    def flaky(s, d, root=""):
        n[0] += 1
        if n[0] == 2:
            tags.update(root, lambda data: data["aliases"].update({"别人刚设的": "户外"}))   # 同时别处设了一条
            raise tags.TagsError("模拟失败")
        return real(s, d, root)
    monkeypatch.setattr(tags, "set_alias", flaky)
    before = dict(tags.load(lib)["aliases"])
    with pytest.raises(org.OrganizeError, match="撤回"):
        org.apply_instruction({"action": "merge", "src": ["户外", "环保"], "dst": "自然与环境"}, [], lib)
    after = tags.load(lib)["aliases"]
    assert after.pop("别人刚设的") == "户外" and after == before


def test_对话文件写不进去给原因(lib, monkeypatch):
    from apps.read import server
    from core import atomic

    def boom(*a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(atomic, "write_json", boom)
    with pytest.raises(tag_chats.StoreError, match="写不进去"):
        tag_chats.clear_all()
    r = server.app.test_client().post("/api/tags/organize/clear", json={"all": True})
    assert r.status_code == 400 and "写不进去" in r.get_json()["error"]
