"""订阅里定期发布的系列自动折叠（core/series_fold.py）：候选和结构信号、模型确认、记录和撤销、阅读页接口、
信息批次（apps/summit/tracking.run_batch）只在写入新文章后调。
笔记库是临时目录（SPARK_VAULT），设置目录由 conftest 指到临时目录；模型都是替身，不联网。"""

import json
import os
import sys
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import organize_rules, series_fold as sf  # noqa: E402

NOW = 1796500000.0

GHOSTTY = [f"Ghostty Devlog {i:03d}" for i in range(1, 7)] + [
    "Zig Parser", "Zig Tokenizer", "My AI Adoption Journey", "Ghostty Is Leaving GitHub", "Libghostty 1.0",
    "The Tao of Vagrant", "Packer", "Superlogical", "Integrating Zig and SwiftUI", "Everyone Should Know SIMD"]
ANTIREZ = ["Redis 3.2.0 is out!", "Redis 6.0.0 GA is out!", "Redis 6 RC1 is out today",
           "Redis is open source again", "Redis patterns for coding", "Redis will remain BSD licensed",
           "Writing Wohpe", "Scaling HNSWs", "We are destroying software", "Side projects"]
PLURALISTIC = [f"Pluralistic: {t} ({i:02d} Nov 2026)" for i, t in enumerate(
    ["Load-bearing", "Free lunches", "The Debt Trap", "Autodoxing", "Separable", "Formalities", "I told you so"], start=1)]


def ask_series(name="Ghostty 开发日志", calls=None):
    def ask(prompt, max_tokens=0, timeout=0):
        if calls is not None:
            calls.append(prompt)
        n = prompt.count("\n组 ") + (1 if prompt.startswith("组 ") else 0)
        return json.dumps({"groups": [{"id": i, "is_series": True, "name": name} for i in range(1, n + 1)]},
                          ensure_ascii=False)
    return ask


def ask_no(prompt, max_tokens=0, timeout=0):
    n = prompt.count("\n组 ")
    return json.dumps({"groups": [{"id": i, "is_series": False, "name": ""} for i in range(1, n + 1)]})


@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    (v / "Spark").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    return str(v)


def make_sub(vault, name, titles):
    folder = os.path.join(vault, "Spark", "信息", name)
    os.makedirs(folder, exist_ok=True)
    for i, t in enumerate(titles):
        day = f"202611{(i % 28) + 1:02d}"
        safe = t.replace("/", "_").replace(":", "_")
        with open(os.path.join(folder, f"{day}_{i:03d}_{safe}.md"), "w", encoding="utf-8") as f:
            f.write(f"# {t}\n\n- 来源：{name}\n- 发布时间：2026年11月{(i % 28) + 1}日\n\n## 小结\n\n正文\n")
    return folder


# ---------------------------------------------------------------- 候选和结构信号

def prefixes(titles):
    return {sf.rule_title(c["prefix"]): c["signals"] for c in sf.candidates(titles)}


def test_ghostty_devlog_candidate_numbered():
    got = prefixes(GHOSTTY)
    assert set(got) == {"Ghostty Devlog"}
    assert "numbered" in got["Ghostty Devlog"] and "series_word" in got["Ghostty Devlog"]


def test_single_product_word_not_candidate_even_with_versions():
    # 「Redis 3.2.0」「Redis 6.0.0」「Redis 6 RC1」三篇后面紧跟版本，也不当候选：单个公司、产品名
    assert "Redis" not in prefixes(ANTIREZ)
    # 不在产品名单里的单词：后面跟版本的只占少数，也不当候选
    assert "Foo" not in prefixes(["Foo 1.0 is out", "Foo 2.0 is out", "Foo is nice", "Foo again", "Foo more", "Foo why"])


def test_single_word_with_dates_or_series_word():
    assert "dated" in prefixes(PLURALISTIC)["Pluralistic"]
    assert "series_word" in prefixes(["Quoting Ann", "Quoting Bob", "Quoting Cy", "Other"])["Quoting"]


def test_generic_first_word_and_too_few():
    assert prefixes(["How to cook rice", "How to cook pasta", "How to cook eggs"]) == {}
    assert prefixes(["Ghostty Devlog 001", "Ghostty Devlog 002", "Zig"]) == {}


def test_longer_prefix_covering_same_members_dropped_and_same_titles():
    titles = ['"No way to prevent this" say users of only language where this regularly happens'] * 4 + ["Other post"]
    got = prefixes(titles)
    assert list(got) == ["No way to prevent this"] and "same" in got["No way to prevent this"]


def test_chinese_prefix():
    titles = ["机器之心周报 第12期：模型", "机器之心周报 第13期：芯片", "机器之心周报 第14期：机器人", "今天的新闻"]
    got = prefixes(titles)
    key = next(k for k in got if k.startswith("机器之心周报"))
    assert "series_word" in got[key]


def test_no_signal_prefix_listed_but_not_planned(vault):
    make_sub(vault, "a16z", [f"Investing in Co{i}" for i in range(5)] + [f"Essay about {w}" for w in ("cats", "dogs", "fish", "owls", "bees")])
    from core import tag_organize
    lib = tag_organize._library(vault)
    rows = sf._sub_rows(lib, "信息/a16z")
    assert any(sf.rule_title(c["prefix"]) == "Investing in" and not c["signals"] for c in sf.candidates([r["title"] for r in rows]))
    assert sf.plan(rows, "信息/a16z", [], {}) == []


# ---------------------------------------------------------------- 跑一个订阅

def test_run_creates_rule_and_notice(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    calls = []
    res = sf.run(folder, "mitchellh", ask_series(calls=calls), first=True, now=NOW)
    assert [c["name"] for c in res["created"]] == ["Ghostty 开发日志"] and res["created"][0]["count"] == 6
    rules = organize_rules.load(vault)
    assert rules[0]["where"] == {"types": ["track"], "folder": "信息/mitchellh.com", "title_contains": "Ghostty Devlog"}
    assert len(calls) == 1 and "Ghostty Devlog 001" in calls[0]
    for bad in ("作者认为", "文章指出", "这篇文章", "播客", "节目"):
        assert bad not in sf.PROMPT
    n = sf.notices(vault)
    assert n[0]["kind"] == "created" and n[0]["text"] == "新订阅 mitchellh：已把 6 篇「Ghostty 开发日志」收成一组"
    # 列表里真的收成一组
    items = [{"id": f"信息/mitchellh.com/x{i}.md", "title": t} for i, t in enumerate(GHOSTTY)]
    organize_rules.annotate(items, vault)
    assert sum(1 for it in items if it.get("fold")) == 6
    # 再跑一次：已经建过，不再问模型
    calls.clear()
    assert sf.run(folder, "mitchellh", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_model_says_not_series(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    res = sf.run(folder, "mitchellh", ask_no, now=NOW)
    assert res["created"] == [] and organize_rules.load(vault) == []
    # 记成模型说过不是：成员没多出来就不再问
    calls = []
    assert sf.run(folder, "mitchellh", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_model_unavailable_creates_nothing_and_retries(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    res = sf.run(folder, "mitchellh", None, now=NOW)
    assert res["asked"] == 1 and res["error"] and organize_rules.load(vault) == []

    def broken(prompt, max_tokens=0, timeout=0):
        raise RuntimeError("Ollama 没开")
    assert sf.run(folder, "mitchellh", broken, now=NOW)["created"] == []
    assert organize_rules.load(vault) == [] and sf.notices(vault) == []
    # 模型回来了：下次照常建
    assert sf.run(folder, "mitchellh", ask_series(), now=NOW)["created"]


def test_unparsable_reply_backs_off_until_subscription_grows(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    calls = []

    def junk(prompt, max_tokens=0, timeout=0):
        calls.append(prompt)
        return "不是 JSON"
    assert sf.run(folder, "mitchellh", junk, now=NOW)["error"]
    assert sf.run(folder, "mitchellh", junk, now=NOW)["asked"] == 0 and len(calls) == 1   # 退避：不再问
    make_sub(vault, "mitchellh.com", GHOSTTY + ["Ghostty Devlog 007", "Ghostty Devlog 008", "Ghostty Devlog 009"])
    assert sf.run(folder, "mitchellh", ask_series(), now=NOW)["created"]   # 多出 3 篇：再问


def test_existing_rule_skips(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    organize_rules.add("Ghostty 开发日志", {"source_contains": "mitchellh", "title_contains": "Ghostty Devlog"}, vault, NOW)
    calls = []
    assert sf.run(folder, "mitchellh", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_existing_folder_rule_skips(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    organize_rules.add("日志", {"folder": "信息/mitchellh.com", "title_contains": "devlog"}, vault, NOW)
    calls = []
    assert sf.run(folder, "mitchellh", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_undo_deletes_rule_and_never_again(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    sf.run(folder, "mitchellh", ask_series(), now=NOW)
    nid = sf.notices(vault)[0]["id"]
    sf.undo(nid, vault, now=NOW)
    assert organize_rules.load(vault) == [] and sf.notices(vault) == []
    calls = []
    assert sf.run(folder, "mitchellh", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_deleted_elsewhere_recorded_as_deleted(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    rid = sf.run(folder, "mitchellh", ask_series(), now=NOW)["created"][0]["rule_id"]
    organize_rules.remove(rid, vault)          # 在整理对话、手机上删掉的
    assert sf.notices(vault) == []
    calls = []
    assert sf.run(folder, "mitchellh", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []
    assert sf._read()["deleted"][0]["where"]["title_contains"] == "Ghostty Devlog"


def test_bad_rules_file_not_taken_as_deleted(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    sf.run(folder, "mitchellh", ask_series(), now=NOW)
    path = organize_rules.rules_path(vault)
    good = open(path, encoding="utf-8").read()
    with open(path, "w", encoding="utf-8") as f:
        f.write("{坏的")
    assert sf.notices(vault)[0]["kind"] == "created"      # 读不出来：不核对，记录还在
    os.remove(path)
    assert len(sf.notices(vault)) == 1
    with open(path, "w", encoding="utf-8") as f:
        f.write(good)
    assert len(sf.notices(vault)) == 1


def test_majority_only_suggested_then_accept(vault):
    folder = make_sub(vault, "pluralistic.net", PLURALISTIC)
    res = sf.run(folder, "pluralistic", ask_series("Pluralistic 每日合集"), first=True, now=NOW)
    assert res["created"] == [] and [s["name"] for s in res["suggested"]] == ["Pluralistic 每日合集"]
    assert organize_rules.load(vault) == []
    n = sf.notices(vault)
    assert n[0]["kind"] == "suggested" and n[0]["text"] == "pluralistic 里大部分是「Pluralistic 每日合集」，要折起来吗"
    rule = sf.accept(n[0]["id"], vault, now=NOW)
    assert organize_rules.load(vault)[0]["id"] == rule["id"] and sf.notices(vault) == []


def test_dismiss_suggestion_never_again(vault):
    folder = make_sub(vault, "pluralistic.net", PLURALISTIC)
    sf.run(folder, "pluralistic", ask_series("合集"), now=NOW)
    sf.dismiss(sf.notices(vault)[0]["id"], now=NOW)
    assert sf.notices(vault) == []
    calls = []
    assert sf.run(folder, "pluralistic", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_dismiss_created_keeps_rule(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    sf.run(folder, "mitchellh", ask_series(), now=NOW)
    sf.dismiss(sf.notices(vault)[0]["id"], now=NOW)
    assert sf.notices(vault) == [] and len(organize_rules.load(vault)) == 1


def test_folder_outside_vault_does_nothing(vault, tmp_path):
    other = tmp_path / "elsewhere" / "Spark" / "信息" / "mitchellh.com"
    other.mkdir(parents=True)
    calls = []
    assert sf.run(str(other), "x", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_folder_outside_spark_with_articles_never_asks_or_writes(vault, tmp_path):
    """订阅文件夹不在笔记库的 Spark/ 下（库外、库内但不在 Spark/、Spark/ 外一层）：
    文章再多也不调模型、不建规则、不写 series-fold 记录。"""
    spots = [
        tmp_path / "elsewhere" / "Spark" / "信息" / "mitchellh.com",   # 库外，也叫 Spark/信息
        os.path.join(vault, "信息", "mitchellh.com"),                    # 库内，不在 Spark/ 下
        os.path.join(vault, "mitchellh.com"),                            # 库根下一层
        os.path.join(vault, "Spark", "..", "mitchellh.com"),            # 经 .. 绕出 Spark/
    ]
    rules_file = os.path.join(vault, ".organize-rules.json")
    for spot in spots:
        folder = str(spot)
        os.makedirs(folder, exist_ok=True)
        for i, t in enumerate(GHOSTTY):
            with open(os.path.join(folder, f"2026110{i % 9 + 1}_{i:03d}.md"), "w", encoding="utf-8") as f:
                f.write(f"# {t}\n\n- 来源：mitchellh\n\n## 小结\n\n正文\n")
    store = sf.store_path()
    for spot in spots:
        calls = []
        res = sf.run(str(spot), "mitchellh", ask_series(calls=calls), first=True, now=NOW)
        assert res == {"created": [], "suggested": [], "asked": 0, "error": ""}
        assert calls == []
        assert not os.path.exists(rules_file)
        assert organize_rules.load(vault) == []
        assert sf.notices(vault) == []
        assert not os.path.exists(store)


def test_parse_reply():
    assert sf.parse_reply('```json\n{"groups": [{"id": 1, "is_series": true, "name": "很长很长很长很长很长很长很长很长的组名"},'
                          ' {"id": "2", "is_series": false}, {"id": 9, "is_series": true, "name": "x"}]}\n```', 2) == \
        {1: "很长很长很长很长很长很长很长很长"[:16], 2: None}
    with pytest.raises(sf.SeriesError):
        sf.parse_reply("没有", 1)


def test_after_batch_uses_llm_and_first(vault, monkeypatch):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    seen = {}

    def fake_run(folder_abs, sub_name="", ask=None, *, first=False, **kw):
        seen.update(folder=folder_abs, name=sub_name, ask=ask, first=first)
        return {"created": [], "suggested": [], "asked": 0, "error": ""}
    monkeypatch.setattr(sf, "run", fake_run)
    sf.after_batch({"folder": folder, "name": "mitchellh"}, len(GHOSTTY), {"backend": "ollama", "model": "m"})
    assert seen["first"] is True and seen["ask"] is not None and seen["name"] == "mitchellh"
    seen.clear()
    sf.after_batch({"folder": folder, "name": "mitchellh"}, 0, {"backend": "ollama"})
    assert seen == {}
    sf.after_batch({"folder": folder, "name": "mitchellh"}, 2, None)
    assert seen["ask"] is None and seen["first"] is False


# ---------------------------------------------------------------- 阅读页接口

def test_read_api(vault):
    from apps.read import server as read_server
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    sf.run(folder, "mitchellh", ask_series(), now=NOW)
    c = read_server.app.test_client()
    got = c.get("/api/series-fold").get_json()["notices"]
    assert got[0]["action"] == "撤销"
    assert c.post("/api/series-fold/undo", json={"id": "nothex"}).status_code == 400
    assert c.post("/api/series-fold/nope", json={"id": got[0]["id"]}).status_code == 400
    r = c.post("/api/series-fold/undo", json={"id": got[0]["id"]})
    assert r.status_code == 200 and r.get_json()["notices"] == [] and organize_rules.load(vault) == []
    assert c.post("/api/series-fold/undo", json={"id": got[0]["id"]}).status_code == 400


# ---------------------------------------------------------------- 信息批次只在写入新文章后调

def test_run_batch_calls_after_sub_only_when_written(tmp_path):
    from apps.summit import tracking
    subs = []
    for name in ("A", "B"):
        folder = tmp_path / "Spark" / "信息" / name
        folder.mkdir(parents=True)
        subs.append({"id": name, "name": name, "folder": str(folder)})
    entries = {"A": [{"id": "a1", "title": "x", "url": "https://e/a1"}, {"id": "a2", "title": "y", "url": "https://e/a2"}],
               "B": [{"id": "b1", "title": "z", "url": "https://e/b1"}]}
    calls = []

    def fake_process(sub, entry, **kw):
        if sub["name"] == "B":
            return {"ok": False, "error": "抓不到"}
        return {"ok": True, "title": entry["title"], "summary": {}, "relative_path": entry["id"] + ".md"}

    def after(sub, n, **kw):
        calls.append((sub["name"], n, kw["llm"]))
    llm = {"backend": "fake", "model": "m", "api_key": "", "api_base": ""}
    with mock.patch.object(tracking, "list_entries", side_effect=lambda sub, **kw: {"entries": entries[sub["name"]]}), \
         mock.patch.object(tracking, "process_item", side_effect=fake_process), \
         mock.patch.object(tracking, "folder_tags", return_value=[]):
        tracking.run_batch([(subs[0], ["a1", "a2"]), (subs[1], ["b1"])], output_dir=str(tmp_path), llm=llm,
                           make_brief=False, after_sub=after)
        assert calls == [("A", 2, llm)]
        # 停止：不调
        calls.clear()
        tracking.run_batch([(subs[0], ["a1"])], output_dir=str(tmp_path), llm=llm, make_brief=False,
                           stop_flag=lambda: True, after_sub=after)
        assert calls == []
        # 它出错不算批次失败
        r = tracking.run_batch([(subs[0], ["a1"])], output_dir=str(tmp_path), llm=llm, make_brief=False,
                               after_sub=lambda *a, **k: 1 / 0)
        assert r["processed"] == 1 and r["failed"] == []


# ---------------------------------------------------------------- 审查补的用例

def test_bad_rules_file_blocks_run(vault):
    """必修 1：规则文件坏了：不问模型、不建、不挪坏文件。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    path = organize_rules.rules_path(vault)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    bad = '{"version":1,"rules":[{"id":"aaaaaaaaaaaa"}] <<<< conflict'
    with open(path, "w", encoding="utf-8") as f:
        f.write(bad)
    calls = []
    res = sf.run(folder, "m", ask_series(calls=calls), now=NOW)
    assert res["asked"] == 0 and res["error"] and calls == []
    assert open(path, encoding="utf-8").read() == bad
    assert [f for f in os.listdir(os.path.dirname(path)) if f.startswith(".organize-rules")] == [os.path.basename(path)]
    # rules 不是列表也一样
    with open(path, "w", encoding="utf-8") as f:
        f.write('{"version": 1, "rules": {}}')
    assert sf.run(folder, "m", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_records_are_per_vault(tmp_path, monkeypatch):
    """必修 2：换笔记库：另一个库看不到、也不核对这个库的记录；回来以后照旧。"""
    va, vb = tmp_path / "A", tmp_path / "B"
    for v in (va, vb):
        (v / "Spark").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(va))
    folder = make_sub(str(va), "mitchellh.com", GHOSTTY)
    sf.run(folder, "m", ask_series(), now=NOW)
    nid = sf.notices(str(va))[0]["id"]
    monkeypatch.setenv("SPARK_VAULT", str(vb))
    organize_rules.add("用户B", {"title_contains": "Hello"}, str(vb), NOW)
    assert sf.notices(str(vb)) == []
    with pytest.raises(sf.SeriesError):
        sf.undo(nid, str(vb))
    data = sf._read()
    assert len(data["auto"]) == 1 and not data.get("deleted")
    assert data["auto"][0]["vault"] == os.path.realpath(str(va))
    # B 里同一个订阅照样能建（A 的记录不挡）
    folder_b = make_sub(str(vb), "mitchellh.com", GHOSTTY)
    assert sf.run(folder_b, "m", ask_series(), now=NOW)["created"]
    monkeypatch.setenv("SPARK_VAULT", str(va))
    assert [n["id"] for n in sf.notices(str(va))] == [nid]


@pytest.mark.parametrize("titles,expect", [
    (["Devlog 001", "Devlog 002", "Devlog 003", "Hello world"], "suggested"),          # 3/4 = 75%
    (["Devlog 001", "Devlog 002", "Devlog 003"], "suggested"),                         # 100%，只有 3 篇
    (["Devlog 001", "Devlog 002", "Devlog 003", "a b", "c d"], "suggested"),            # 3/5 = 60% 正好
    (["Devlog 001", "Devlog 002", "Devlog 003", "a b", "c d", "e f"], "created"),       # 3/6 = 50%
])
def test_majority_has_no_lower_bound(vault, titles, expect):
    """必修 3：60% 不设篇数下限，60% 正好算多数。"""
    folder = make_sub(vault, "tiny.blog", titles)
    res = sf.run(folder, "tiny", ask_series("开发日志"), now=NOW)
    assert (len(res["created"]), len(res["suggested"])) == ((1, 0) if expect == "created" else (0, 1))


def test_record_write_failure_removes_new_rule(vault, monkeypatch):
    """应修 4：记录写不进去：刚建的规则删掉。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)

    def boom(change):
        raise sf.SeriesError("写不进去")
    monkeypatch.setattr(sf, "_update", boom)
    res = sf.run(folder, "m", ask_series(), now=NOW)
    assert res["created"] == [] and res["error"] and organize_rules.load(vault) == []


def test_accept_record_write_failure_removes_rule(vault, monkeypatch):
    folder = make_sub(vault, "pluralistic.net", PLURALISTIC)
    sf.run(folder, "p", ask_series("合集"), now=NOW)
    nid = sf.notices(vault)[0]["id"]

    def boom(change):
        raise sf.SeriesError("写不进去")
    monkeypatch.setattr(sf, "_update", boom)
    with pytest.raises(sf.SeriesError):
        sf.accept(nid, vault, now=NOW)
    assert organize_rules.load(vault) == []


def test_bad_store_skips_run_and_keeps_file(vault):
    """应修 5：series-fold.json 坏了：整次跳过，不挪坏文件，删过的不会被重建。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    sf.run(folder, "m", ask_series(), now=NOW)
    sf.undo(sf.notices(vault)[0]["id"], vault, now=NOW)
    with open(sf.store_path(), "a", encoding="utf-8") as f:
        f.write("garbage")
    before = open(sf.store_path(), encoding="utf-8").read()
    calls = []
    res = sf.run(folder, "m", ask_series(calls=calls), now=NOW)
    assert res["asked"] == 0 and res["error"] and calls == [] and organize_rules.load(vault) == []
    assert open(sf.store_path(), encoding="utf-8").read() == before
    assert sf.notices(vault) == []


def test_rules_full_does_not_ask(vault):
    """应修 6：规则满了不问模型。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    for i in range(organize_rules.MAX_RULES):
        organize_rules.add(f"r{i}", {"title_contains": f"zzz{i}"}, vault, NOW)
    calls = []
    res = sf.run(folder, "m", ask_series(calls=calls), now=NOW)
    assert res["asked"] == 0 and calls == [] and res["error"]


def test_folder_condition_not_matching_longer_subscription(vault):
    """应修 7：条件用 folder：名字更长的订阅不被一起折。"""
    folder = make_sub(vault, "simon", [f"Weekly Notes {i}" for i in range(1, 5)] + ["a b", "c d", "e f", "g h"])
    make_sub(vault, "simonwillison.net", ["Weekly Notes on my life", "Weekly Notes: the tooling I use", "Why I love SQLite"])
    sf.run(folder, "simon", ask_series("周记"), now=NOW)
    assert organize_rules.load(vault)[0]["where"]["folder"] == "信息/simon"
    items = [{"id": "信息/simonwillison.net/x.md", "title": "Weekly Notes on my life"},
             {"id": "信息/simon/y.md", "title": "Weekly Notes 9"}]
    organize_rules.annotate(items, vault)
    assert [bool(it.get("fold")) for it in items] == [False, True]


def test_old_source_contains_records_still_match(vault):
    """应修 7：老写法（source_contains）的删过记录换算成「文件夹 + 开头」也能对上。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)

    def seed(data):
        data["deleted"] = [{"vault": sf.vault_key(vault), "where": {"types": ["track"], "source_contains": "mitchellh.com",
                                                                    "title_contains": "ghostty devlog"}, "at": NOW}]
    sf._update(seed)
    calls = []
    assert sf.run(folder, "m", ask_series(calls=calls), now=NOW)["asked"] == 0 and calls == []


def test_product_word_with_only_numbered_not_asked():
    """应修 8：产品名开头只有编号信号：不交给模型；有系列词照旧。"""
    titles = ["Gemini Robotics 2.5 accelerates dexterity", "Gemini Robotics 2 brings intelligence",
              "Gemini Robotics 3 is here", "Other"]
    got = prefixes(titles)
    assert got.get("Gemini Robotics", []) == []
    assert "numbered" in prefixes(GHOSTTY)["Ghostty Devlog"]


def test_run_batch_skips_after_sub_when_stopped_during_last_item(tmp_path):
    """应修 9：最后一条处理完时点了停止：不调认系列。"""
    from apps.summit import tracking
    folder = tmp_path / "Spark" / "信息" / "A"
    folder.mkdir(parents=True)
    sub = {"id": "A", "name": "A", "folder": str(folder)}
    flag = {"stop": False}

    def fake_process(sub, entry, **kw):
        flag["stop"] = True       # 处理这一条的时候用户点了停止
        return {"ok": True, "title": "x", "summary": {}, "relative_path": "x.md"}
    calls = []
    with mock.patch.object(tracking, "list_entries", return_value={"entries": [{"id": "a1", "title": "x", "url": "https://e/a"}]}), \
         mock.patch.object(tracking, "process_item", side_effect=fake_process), \
         mock.patch.object(tracking, "folder_tags", return_value=[]):
        tracking.run_batch([(sub, ["a1"])], output_dir=str(tmp_path), llm={"backend": "fake"}, make_brief=False,
                           stop_flag=lambda: flag["stop"], after_sub=lambda *a, **k: calls.append(a))
    assert calls == []


def test_undo_when_rule_already_gone_and_when_rules_unreadable(vault):
    """应修 10：规则已经不在：照样记成删过；规则文件读不出来：报错，不改记录。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    rid = sf.run(folder, "m", ask_series(), now=NOW)["created"][0]["rule_id"]
    nid = sf.notices(vault)[0]["id"]
    path = organize_rules.rules_path(vault)
    good = open(path, encoding="utf-8").read()
    with open(path, "w", encoding="utf-8") as f:
        f.write("{坏的")
    with pytest.raises(sf.SeriesError):
        sf.undo(nid, vault, now=NOW)
    assert len(sf._read()["auto"]) == 1
    with open(path, "w", encoding="utf-8") as f:
        f.write(good)
    # 规则在别处删了、记录还没核对：撤销照样成功
    def strip(data):
        data["rules"] = []
    from core import tag_chats
    tag_chats.update_store(path, strip)
    sf.undo(nid, vault, now=NOW)
    assert sf._read()["deleted"][0]["where"]["title_contains"] == "Ghostty Devlog" and not sf._read()["auto"]
    assert rid not in {r["id"] for r in organize_rules.load(vault)}


def test_api_action_notices_failure_returns_json(vault, monkeypatch):
    """可选 13：改好以后取提示出错：返回 JSON，不是 500。"""
    from apps.read import server as read_server
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    sf.run(folder, "m", ask_series(), now=NOW)
    nid = sf.notices(vault)[0]["id"]

    def broken(root=""):
        raise sf.SeriesError("坏了")
    monkeypatch.setattr(sf, "notices", broken)
    r = read_server.app.test_client().post("/api/series-fold/dismiss", json={"id": nid})
    assert r.status_code == 200 and r.get_json()["notices"] == [] and r.get_json()["error"]


def test_ask_at_most_eight_candidates(vault):
    """可选 15：一个订阅一次最多问 8 条。"""
    titles = []
    for k in range(10):
        titles += [f"Series{k} Weekly {i}" for i in range(1, 4)]
    titles += [f"post {i} words here" for i in range(60)]
    folder = make_sub(vault, "big.blog", titles)
    calls = []
    res = sf.run(folder, "big", ask_series(calls=calls), now=NOW)
    assert res["asked"] == 8 and calls[0].count("\n组 ") == 8


def test_combined_auto_over_majority_becomes_suggestion(vault):
    """可选 16：同一次自动建的合起来到了 60%：让它到 60% 的那条只建议。"""
    titles = ([f"Alpha Weekly {i}" for i in range(1, 4)] + [f"Beta Digest {i}" for i in range(1, 4)]
              + ["one two", "three four", "five six", "seven eight"])        # 3+3 / 10
    folder = make_sub(vault, "two.blog", titles)
    res = sf.run(folder, "two", ask_series("系列"), now=NOW)
    assert len(res["created"]) == 1 and len(res["suggested"]) == 1


def test_folder_rule_skip_and_all_members_folded_are_separate_paths(vault):
    """M7 / M14：文件夹规则覆盖（成员没全折）和「成员全在别组」（规则不覆盖）分开测。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    # 文件夹规则只覆盖标题条件，命中的是别的篇（成员没有全折）：靠 _covered 的 folder 分支跳过
    organize_rules.add("别的", {"folder": "信息/mitchellh.com", "title_contains": "ghostty devlog 00"}, vault, NOW)
    organize_rules.remove(organize_rules.load(vault)[0]["id"], vault)
    organize_rules.add("日志（文件夹）", {"folder": "信息", "title_contains": "Devlog"}, vault, NOW)
    from core import tag_organize
    lib = tag_organize._library(vault)
    rows = sf._sub_rows(lib, "信息/mitchellh.com")
    rules = organize_rules.load(vault)
    assert sf._covered(sf.rule_where("信息/mitchellh.com", "Ghostty Devlog"), "mitchellh.com", rules, "信息/mitchellh.com")
    assert sf.plan(rows, "信息/mitchellh.com", rules, {}) == []


def test_all_members_already_folded_by_unrelated_rule(vault):
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    organize_rules.add("全部 mitchellh", {"folder": "信息/mitchellh.com"}, vault, NOW)   # 标题条件不相干：_covered 不认
    from core import tag_organize
    rules = organize_rules.load(vault)
    assert sf._covered(sf.rule_where("信息/mitchellh.com", "Ghostty Devlog"), "mitchellh.com", rules, "信息/mitchellh.com") is None
    rows = sf._sub_rows(tag_organize._library(vault), "信息/mitchellh.com")
    assert sf.plan(rows, "信息/mitchellh.com", rules, {}) == []


def test_overlapping_candidates_in_one_run(vault):
    """M11：同一次里重叠的候选：长的先建，短的那条（覆盖长的）建前再查，被当成已覆盖跳过。"""
    titles = ([f"Weekly Links {i}" for i in range(1, 4)] + [f"Weekly roundup {i}" for i in range(1, 4)]
              + [f"misc post {w}" for w in "abcdefghijklmn"])
    folder = make_sub(vault, "o.blog", titles)
    calls = []
    res = sf.run(folder, "o", ask_series(calls=calls), now=NOW)
    names = [r["where"]["title_contains"] for r in organize_rules.load(vault)]
    # 「Weekly」被「Weekly Links」「Weekly roundup」覆盖时只留长的
    assert "Weekly" not in names and len(names) == len(res["created"]) >= 1


def test_single_product_word_with_dates_not_candidate():
    """M15：产品名单独一个词，后面全带日期也不当候选（日期信号不受第 8 条影响，靠 PRODUCT_WORDS 拦）。"""
    titles = ["Redis: news (01 Nov 2026)", "Redis: more (02 Nov 2026)", "Redis: again (03 Nov 2026)", "x y"]
    assert "Redis" not in prefixes(titles)
    assert "dated" in prefixes([t.replace("Redis", "Weeknotes") for t in titles])["Weeknotes"]


def test_api_rejects_bad_id_even_for_dismiss(vault):
    """M10：dismiss 对不认识的 id 不报错，所以 id 的写法要在接口里先查。"""
    from apps.read import server as read_server
    c = read_server.app.test_client()
    assert c.post("/api/series-fold/dismiss", json={"id": "nothex"}).status_code == 400
    assert c.post("/api/series-fold/dismiss", json={"id": 123}).status_code == 400
    assert c.post("/api/series-fold/dismiss", json={"id": "0123456789ab"}).status_code == 200


def test_after_batch_swallows_errors(vault, monkeypatch):
    """M13：认系列出了任何错都不抛给批次。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)

    def boom(*a, **k):
        raise RuntimeError("意外")
    monkeypatch.setattr(sf, "run", boom)
    res = sf.after_batch({"folder": folder, "name": "m"}, 2, None)
    assert res["created"] == [] and "意外" in res["error"]


def test_rules_file_broken_while_asking_model(vault):
    """必修 1：问模型的时候规则文件被改坏了（同步、手改）：建之前再查一次，不建、不挪坏文件。"""
    folder = make_sub(vault, "mitchellh.com", GHOSTTY)
    path = organize_rules.rules_path(vault)
    bad = '{"version":1,"rules":[] <<<< conflict'

    def ask(prompt, max_tokens=0, timeout=0):
        with open(path, "w", encoding="utf-8") as f:
            f.write(bad)
        return ask_series()(prompt)
    res = sf.run(folder, "m", ask, now=NOW)
    assert res["created"] == [] and res["error"]
    assert open(path, encoding="utf-8").read() == bad
    assert [f for f in os.listdir(os.path.dirname(path)) if f.startswith(".organize-rules")] == [os.path.basename(path)]


def test_folder_rel_boundaries(tmp_path):
    v = tmp_path / "vault"
    spark = v / "Spark"
    outside = tmp_path / "outside"
    for d in (spark / "信息" / "x", spark / "信息" / "x" / "y", v / "信息" / "x", v / "x",
              tmp_path / "x", outside, v / "SparkOld" / "信息" / "x"):
        d.mkdir(parents=True)
    os.symlink(outside, spark / "信息" / "link")
    root = str(v)
    assert sf._folder_rel(str(spark / "信息" / "x"), root) == "信息/x"
    assert sf._folder_rel(str(tmp_path / "x"), root) is None            # 库外
    assert sf._folder_rel(str(v / "信息" / "x"), root) is None          # 库内但不在 Spark/ 下
    assert sf._folder_rel(str(v / "x"), root) is None                   # 库根下一层
    assert sf._folder_rel(str(spark / ".." / "x"), root) is None        # 经 .. 绕出
    assert sf._folder_rel(str(spark / "信息"), root) is None            # 太浅
    assert sf._folder_rel(str(spark / "信息" / "x" / "y"), root) is None  # 太深
    assert sf._folder_rel(str(spark / "信息" / "link"), root) is None   # 符号链接指到 Spark/ 外
    assert sf._folder_rel(str(v / "SparkOld" / "信息" / "x"), root) is None  # 名字以 Spark 开头
    # 只差一层的 SparkOld：没有 os.sep 时 relpath 是 "../SparkOld"，层数刚好 1，只有 startswith 的 os.sep 能挡住
    assert sf._folder_rel(str(v / "SparkOld"), root) is None
