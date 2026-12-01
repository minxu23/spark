"""tools/relayout_output.py：output/ → Spark/报告/。全在临时笔记库 + 临时 SPARK_HOME 上跑，不调模型、不联网。"""

import hashlib
import json
import os

import pytest

from core import output_layout, vault_moves
from tools import relayout_output as ro

SUB = "Anthropic News"
SINGLE = "技术洞察报告_推理成本与Token经济学_20260913.md"
RSI = "技术洞察报告_RSI已走到哪一步_20261015"
DC = ["技术洞察报告_数据中心供电_20260916.md", "欧洲对照_数据中心供电_20260916.md",
      "CTO简报_欧洲数据中心供电_20260916.md"]
BRIEF = "20260923 信息简报：Anthropic条款更新.md"
BRIEF_TEXT = (f"# 简报\n\n- 要点 [\\[1\\]](<../{SUB}/a.md>)。\n- 另一条 [原文](../机器之心/b.md#标题)。\n"
              f"- 断的 [x](../机器之心/nope.md)。\n\n```\n[代码里](../{SUB}/a.md)\n```\n\n行内 `[c](../{SUB}/a.md)`。\n")
REPORT_TEXT = ("# 推理成本\n\n见 [[CTO简报_欧洲数据中心供电_20260916]]、[[Spark/信息/Anthropic News/a]]。\n"
               "本来就断的 [索引](../index.md)。\n相对 [原文](<../Spark/信息/Anthropic News/a.md>)。\n")
JOT_TEXT = (f"# 随手记\n\n[[output/{SINGLE[:-3]}]]、[[Spark/信息/简报/{BRIEF[:-3]}|简报]]、"
            f"[[output/复盘/复盘_1]]、[[output/复盘/不存在]]。\n[打开](obsidian://open?vault=v&file=output%2F{SINGLE.replace(' ', '%20')})\n")
OLD_REWRITTEN_KEY = f"output/{RSI}.md"


def _write(path, text, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        f.write(text)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _tree(root):
    """整个目录：文件 → SHA-256，文件夹 → None。"""
    out = {}
    for here, dirs, files in os.walk(root):
        for d in dirs:
            out[os.path.relpath(os.path.join(here, d), root)] = None
        for f in files:
            with open(os.path.join(here, f), "rb") as fh:
                out[os.path.relpath(os.path.join(here, f), root)] = _sha(fh.read())
    return out


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    home = tmp_path / "home"
    trash = tmp_path / "trash"
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.delenv("SPARK_SEARCH_INDEX", raising=False)
    monkeypatch.delenv("SPARK_VAULT", raising=False)
    monkeypatch.setattr(ro, "FAIL_HOOK", None)
    r = str(root)
    out = os.path.join(r, "output")
    _write(os.path.join(out, SINGLE), REPORT_TEXT)
    _write(os.path.join(out, "Jeff Dean & Discovery Loop.md"), "# JD\n")
    for ext in (".md", ".deck.html", ".pptx"):
        _write(os.path.join(out, RSI + ext), f"{RSI}{ext}\n")
    for n in DC:
        _write(os.path.join(out, n), f"# {n}\n\n[[{DC[0][:-3]}]]\n")
    sa = os.path.join(out, ro.SCALE_ACROSS)
    _write(os.path.join(sa, "技术洞察报告_跨园区AI训练的scale_across工程路线_20261018.md"), "# SA\n[t](Talk/transcript.md)\n")
    _write(os.path.join(sa, "Talk", "transcript.md"), "words\n")
    _write(os.path.join(sa, "Talk", ".cache", "x.vtt"), "WEBVTT\n")
    _write(os.path.join(out, "复盘", "复盘_1.md"), "# 复盘\n")
    _write(os.path.join(out, ".cleanup.json"), '{"a": 1}')
    _write(os.path.join(out, ".DS_Store"), "ds")
    _write(os.path.join(out, ".organization-backups", "old", "旧稿.md"), "旧稿\n")
    sp = os.path.join(r, "Spark")
    _write(os.path.join(sp, "信息", SUB, "a.md"), "# a\n")
    _write(os.path.join(sp, "信息", "机器之心", "b.md"), "# b\n")
    _write(os.path.join(sp, "信息", "简报", BRIEF), BRIEF_TEXT)
    _write(os.path.join(sp, "信息", "简报", ".cache", "llm", "k.md"), "cache\n")
    _write(os.path.join(sp, "笔记", "随手记.md"), JOT_TEXT)
    _write(os.path.join(sp, ".tags.json"), json.dumps(
        {"version": 1, "docs": {f"信息/简报/{BRIEF}": ["AI"], f"信息/{SUB}/a.md": ["x"]}, "sources": {}},
        ensure_ascii=False))
    _write(os.path.join(sp, ".moves.json"), "{}")
    prior = {"version": 1, "moved_at": "2026-12-01T21:57:00", "prefixes": {"Spark/信息跟进/": "Spark/信息/"},
             "trashed": ["Spark/a16z/"],
             "rewritten": {OLD_REWRITTEN_KEY: {"before": ["a" * 64], "after": "b" * 64},
                           "Spark/播客/x.md": {"before": ["c" * 64], "after": "d" * 64}}}
    _write(os.path.join(str(home), "state", "vault-moves.json"), json.dumps(prior, ensure_ascii=False))
    os.makedirs(trash)
    return {"root": r, "home": str(home), "trash": str(trash), "prior": prior}


def _apply(w, **kw):
    plan = ro.build_plan(w["root"])
    assert plan["blockers"] == []
    kw.setdefault("check_server", False)
    kw.setdefault("skip_search_index", True)
    kw.setdefault("phone_tasks_confirmed", True)
    return ro.apply(w["root"], plan, trash_dir=w["trash"], **kw)


def _state(w):
    return _tree(w["root"]), _tree(os.path.join(w["home"], "state"))


def _marker(w):
    return os.path.join(w["root"], "Spark", "报告", ".layout")


def test_plan_is_read_only(world):
    before = _state(world)
    plan = ro.build_plan(world["root"])
    assert _state(world) == before
    assert plan["blockers"] == []
    s = plan["summary"]
    assert s["洞察分析 单文件"] == 2 and s["洞察分析 文件夹"] == 3   # RSI、数据中心、Scale Across
    assert s["放进 10 个文件夹的文件"] == 6 and s["简报"] == 1 and s["复盘"] == 1 and s["进废纸篓"] == 1
    assert plan["rewrites"]["brief_links"] == 2   # 断的、代码里的不算
    assert plan["cleanup"]["copy"] is True


def test_full_apply_and_verify(world):
    done = _apply(world)
    r = world["root"]
    ins = os.path.join(r, "Spark", "报告", "洞察分析")
    assert os.path.isfile(os.path.join(ins, SINGLE))
    for ext in (".md", ".deck.html", ".pptx"):
        assert os.path.isfile(os.path.join(ins, "20261015 RSI已走到哪一步", RSI + ext))
    for n in DC:
        assert os.path.isfile(os.path.join(ins, "20260916 数据中心供电", n))
    sa = os.path.join(ins, ro.SCALE_GROUP)
    assert os.path.isfile(os.path.join(sa, "Talk", ".cache", "x.vtt"))
    assert os.path.isfile(os.path.join(r, "Spark", "报告", "复盘", "复盘_1.md"))
    assert os.path.isfile(os.path.join(r, "Spark", "报告", "简报", ".cache", "llm", "k.md"))
    assert not os.path.exists(os.path.join(r, "Spark", "信息", "简报"))
    assert sorted(os.listdir(os.path.join(r, "output"))) == [".DS_Store", ".cleanup.json"]
    assert _read(os.path.join(r, "Spark", "报告", ".cleanup.json")) == '{"a": 1}'
    assert os.listdir(world["trash"]) == [".organization-backups"]
    # 简报链接
    brief = _read(os.path.join(r, "Spark", "报告", "简报", BRIEF))
    assert f"[\\[1\\]](<../../信息/{SUB}/a.md>)" in brief
    assert "[原文](../../信息/机器之心/b.md#标题)" in brief
    assert "[x](../机器之心/nope.md)" in brief                       # 本来就断的不碰
    assert f"```\n[代码里](../{SUB}/a.md)\n```" in brief and f"`[c](../{SUB}/a.md)`" in brief
    # 报告里的链接
    rep = _read(os.path.join(ins, SINGLE))
    assert "(../index.md)" in rep and "[[CTO简报_欧洲数据中心供电_20260916]]" in rep
    assert "[原文](<../../信息/Anthropic News/a.md>)" in rep
    # 全库指向搬走文件的链接
    jot = _read(os.path.join(r, "Spark", "笔记", "随手记.md"))
    assert f"[[Spark/报告/洞察分析/{SINGLE[:-3]}]]" in jot
    assert f"[[Spark/报告/简报/{BRIEF[:-3]}|简报]]" in jot
    assert "[[Spark/报告/复盘/复盘_1]]" in jot
    assert "[[output/复盘/不存在]]" in jot   # 本来就断的不碰
    assert "file=Spark%2F%E6%8A%A5%E5%91%8A%2F" in jot
    # 标签改键
    tags = json.loads(_read(os.path.join(r, "Spark", ".tags.json")))
    assert f"报告/简报/{BRIEF}" in tags["docs"] and f"信息/{SUB}/a.md" in tags["docs"]
    # 别名表
    t = vault_moves.load(vault_moves.moves_path())
    assert t["prefixes"]["Spark/信息跟进/"] == "Spark/信息/" and t["trashed"] == ["Spark/a16z/"]
    assert t["files"][f"output/{SINGLE}"] == f"Spark/报告/洞察分析/{SINGLE}"
    assert t["files"][f"output/{RSI}.pptx"] == f"Spark/报告/洞察分析/20261015 RSI已走到哪一步/{RSI}.pptx"
    assert t["prefixes"]["output/复盘/"] == "Spark/报告/复盘/"
    assert t["prefixes"]["Spark/信息/简报/"] == "Spark/报告/简报/"
    assert t["prefixes"][f"output/{ro.SCALE_ACROSS}/"] == f"Spark/报告/洞察分析/{ro.SCALE_GROUP}/"
    assert vault_moves.resolve_moved(f"Spark/信息跟进/简报/{BRIEF}", t) == f"Spark/报告/简报/{BRIEF}"
    new_key = f"Spark/报告/洞察分析/20261015 RSI已走到哪一步/{RSI}.md"
    assert OLD_REWRITTEN_KEY not in t["rewritten"] and t["rewritten"][new_key]["after"] == "b" * 64
    bkey = f"Spark/报告/简报/{BRIEF}"
    assert t["rewritten"][bkey]["before"] == [_sha(BRIEF_TEXT.encode())]
    assert t["rewritten"][bkey]["after"] == _sha(brief.encode())
    assert _read(os.path.join(r, "Spark", ".moves.json")) == _read(vault_moves.moves_path())
    # 标记
    assert json.loads(_read(_marker(world))) == output_layout.marker_content()
    assert output_layout.is_new_layout(r)
    res = ro.verify(r)
    assert res["ok"], res["problems"]
    assert res["brief_links"]["ok"] == 2 and res["brief_links"]["broken"] == 1
    assert done["moved"] > 0 and done["marker"] == 1
    # 第二次：空计划
    again = ro.build_plan(r)
    assert again["summary"]["要搬"] == 0 and again["rewrites"]["items"] == [] and again["trash"] == []


def test_undo_is_byte_identical(world):
    before = _state(world)
    done = _apply(world)
    assert ro.undo_snapshot(done["snapshot"], check_server=False, skip_search_index=True) == []
    assert _state(world) == before
    assert not os.path.exists(_marker(world))
    assert os.listdir(world["trash"]) == []


STEPS = ["trash", "mkdir", "move", "moves", "cleanup", "rewrite", "clips", "indexes", "moves_table", "marker"]


@pytest.mark.parametrize("step", STEPS)
def test_failure_rolls_back_and_never_leaves_marker(world, monkeypatch, step):
    before = _state(world)

    def hook(s):
        if s == step:
            raise OSError("模拟出错")
    monkeypatch.setattr(ro, "FAIL_HOOK", hook)
    with pytest.raises(ro.RelayoutError, match="全部撤回"):
        _apply(world)
    assert not os.path.exists(_marker(world))
    assert _state(world) == before


@pytest.mark.parametrize("step", STEPS)
def test_rerun_after_hard_stop(world, monkeypatch, step):
    before = _state(world)

    def hook(s):
        if s == step:
            raise ro._Crash()
    monkeypatch.setattr(ro, "FAIL_HOOK", hook)
    with pytest.raises(ro._Crash):
        _apply(world)
    # 标记只在最后一步之后才有
    assert os.path.exists(_marker(world)) == (step == "marker")
    monkeypatch.setattr(ro, "FAIL_HOOK", None)
    snap = ro.find_resumable(world["root"])
    assert snap
    plan = ro.build_plan(world["root"], snap=snap)
    assert plan["blockers"] == [] and plan["resume"] == snap
    done = ro.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True,
                    phone_tasks_confirmed=True)
    res = ro.verify(world["root"])
    assert res["ok"], res["problems"]
    assert ro.find_resumable(world["root"]) is None
    assert ro.undo_snapshot(done["snapshot"], check_server=False, skip_search_index=True) == []
    assert _state(world) == before


def test_undo_keeps_user_edits(world):
    done = _apply(world)
    r = world["root"]
    bp = os.path.join(r, "Spark", "报告", "简报", BRIEF)
    _write(bp, _read(bp) + "\n用户后来加的\n")
    extra = os.path.join(r, "Spark", "报告", "洞察分析", "20261015 RSI已走到哪一步", "新文件.md")
    _write(extra, "新\n")
    failed = ro.undo_snapshot(done["snapshot"], check_server=False, skip_search_index=True)
    assert len(failed) == 4   # 用户改过的简报；多了文件的文件夹和它的两层上级拆不掉
    assert any("改过" in f and BRIEF in f for f in failed)
    assert any("不是空的" in f for f in failed)
    assert not os.path.exists(_marker(world))   # 标记总是先删
    # 简报文件夹挪回了旧位置，用户改过的那版留着
    old_brief = os.path.join(r, "Spark", "信息", "简报", BRIEF)
    assert "用户后来加的" in _read(old_brief)
    assert os.path.isfile(extra)
    assert os.path.isfile(os.path.join(r, "output", f"{RSI}.md"))


def test_undo_removes_marker_first_even_if_changed(world):
    done = _apply(world)
    _write(_marker(world), '{"version": 2}')
    failed = ro.undo_snapshot(done["snapshot"], check_server=False, skip_search_index=True)
    assert failed == []
    assert not os.path.exists(_marker(world))
    assert not os.path.exists(os.path.join(world["root"], "Spark", "报告"))


@pytest.mark.parametrize("answer", [{"busy": False}, OSError("timeout")])
def test_apply_and_undo_require_server_down(world, answer):
    def fetch():
        if isinstance(answer, Exception):
            raise answer
        return answer
    before = _state(world)
    plan = ro.build_plan(world["root"])
    with pytest.raises(ro.RelayoutError):
        ro.apply(world["root"], plan, trash_dir=world["trash"], fetch=fetch, skip_search_index=True,
                 phone_tasks_confirmed=True)
    assert _state(world) == before
    done = ro.apply(world["root"], plan, trash_dir=world["trash"], fetch=lambda: None, skip_search_index=True,
                    phone_tasks_confirmed=True)
    with pytest.raises(ro.RelayoutError):
        ro.undo_snapshot(done["snapshot"], fetch=fetch)
    assert os.path.exists(_marker(world))


def test_blockers(world):
    r = world["root"]
    os.makedirs(os.path.join(r, "output", "不认识的文件夹"))
    _write(os.path.join(r, "output", "技术洞察报告_新的_20261201.md"), "x")
    _write(os.path.join(r, "output", "技术洞察报告_新的_20261201.pptx"), "x")
    _write(os.path.join(r, "Spark", "报告", "复盘", "已有.md"), "x")
    plan = ro.build_plan(r)
    text = "；".join(plan["blockers"])
    assert "不认识的文件夹" in text and "多文件报告" in text and "撞名：Spark/报告/复盘" in text
    with pytest.raises(ro.RelayoutError):
        ro.apply(r, plan, trash_dir=world["trash"], check_server=False)


def test_plan_changed_after_lock_stops(world, monkeypatch):
    plan = ro.build_plan(world["root"])
    _write(os.path.join(world["root"], "Spark", "信息", "简报", BRIEF), BRIEF_TEXT + "改了\n")
    before = _state(world)
    with pytest.raises(ro.RelayoutError, match="不一样"):
        ro.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True,
                 phone_tasks_confirmed=True)
    assert _state(world) == before


def test_snapshot_prefix_not_seen_by_relayout_vault(world):
    from tools import relayout_vault as rv
    monkey_crash = []

    def hook(s):
        if s == "move" and not monkey_crash:
            monkey_crash.append(1)
            raise ro._Crash()
    ro.FAIL_HOOK = hook
    try:
        with pytest.raises(ro._Crash):
            _apply(world)
    finally:
        ro.FAIL_HOOK = None
    assert ro.find_resumable(world["root"])
    assert rv.find_resumable(world["root"]) is None


def test_escaped_md_link_rewrite(tmp_path):
    root = str(tmp_path)
    _write(os.path.join(root, "Spark", "信息", SUB, "a.md"), "x")
    pm = ro.build_pm([{"from": "Spark/信息/简报", "to": "Spark/报告/简报", "alias": "prefix"}])
    ctx = ro.rv.LinkCtx(root, pm, {}, [], set())
    text = f"[\\[1\\]](<../{SUB}/a.md>) [\\[2\\]](../{SUB.replace(' ', '%20')}/a.md)"
    out, c = ro.rewrite_escaped_md(text, "Spark/信息/简报/b.md", "Spark/报告/简报/b.md", ctx)
    assert c["md_link"] == 2
    # 原来是 %XX 编码、全 ASCII 的写法：整条按 quote 写回（同 relayout_vault._encode_like）
    assert out == (f"[\\[1\\]](<../../信息/{SUB}/a.md>) "
                   "[\\[2\\]](../../%E4%BF%A1%E6%81%AF/Anthropic%20News/a.md)")
    again, c2 = ro.rewrite_escaped_md(out, "Spark/信息/简报/b.md", "Spark/报告/简报/b.md", ctx)
    assert again == out and not c2


def test_main_plan_exit_codes(world, capsys):
    assert ro.main(["--vault", world["root"]]) == 0
    assert "不能动手的问题：0 个" in capsys.readouterr().out
    assert ro.main(["--vault", world["root"], "--verify"]) == 1


def test_cable_queue_blocks(world):
    p = os.path.join(world["home"], "cable-tasks.json")
    _write(p, json.dumps({"t1": {"state": "waiting", "title": "复盘"}, "t2": {"state": "done"}}))
    plan = ro.build_plan(world["root"])
    assert any("数据线还有 1 个任务" in b for b in plan["blockers"])
    _write(p, json.dumps({"t1": {"state": "failed"}, "t2": {"state": "released"}}))
    assert ro.build_plan(world["root"])["blockers"] == []
    _write(p, "{坏")
    assert any("读不出来" in b for b in ro.build_plan(world["root"])["blockers"])


def test_phone_tasks_need_confirmation(world, capsys):
    before = _state(world)
    with pytest.raises(ro.RelayoutError, match="confirm-phone-tasks-empty"):
        _apply(world, phone_tasks_confirmed=False)
    assert ro.main(["--vault", world["root"], "--apply", "--no-server-check", "--skip-search-index",
                    "--trash-dir", world["trash"]]) == 1
    assert "confirm-phone-tasks-empty" in capsys.readouterr().err
    assert _state(world) == before
    assert ro.main(["--vault", world["root"], "--apply", "--no-server-check", "--skip-search-index",
                    "--trash-dir", world["trash"], "--confirm-phone-tasks-empty"]) == 0


def test_output_with_only_cleanup_json_is_not_work(world):
    import shutil
    done = _apply(world)
    r = world["root"]
    shutil.rmtree(os.path.join(r, "output"))
    _write(os.path.join(r, "output", ".cleanup.json"), '{"b": 2}')   # 旧位置的发布又把它建回来
    res = ro.verify(r)
    assert res["ok"], res["problems"]
    plan = ro.build_plan(r)
    assert plan["blockers"] == [] and plan["summary"]["要搬"] == 0 and plan["rewrites"]["items"] == []
    assert plan["cleanup"]["copy"] is False
    shutil.rmtree(os.path.join(r, "output"))
    assert ro.verify(r)["ok"]
    # output/ 整个没了也能撤回（先把上一级建出来）
    assert ro.undo_snapshot(done["snapshot"], check_server=False, skip_search_index=True) == []
    assert os.path.isfile(os.path.join(r, "output", SINGLE))
    assert not os.path.exists(_marker(world))


def _stop_at_locked_done(world, monkeypatch):
    """第一次运行写完标记、收尾出错：停在 locked_done。"""
    def boom(*a, **k):
        raise OSError("收尾出错")
    real = ro._finish
    monkeypatch.setattr(ro, "_finish", boom)
    with pytest.raises(ro.RelayoutError, match="收尾时出错"):
        _apply(world)
    monkeypatch.setattr(ro, "_finish", real)
    snap = ro.find_resumable(world["root"])
    assert snap and ro.rv._snap_state(snap)["phase"] == "locked_done"
    assert os.path.exists(_marker(world))
    return snap


@pytest.mark.parametrize("step", ["rewrite", "moves_table", "marker"])
def test_resume_failure_keeps_existing_marker(world, monkeypatch, step):
    snap = _stop_at_locked_done(world, monkeypatch)

    def hook(s):
        if s == step:
            raise OSError("续跑出错")
    monkeypatch.setattr(ro, "FAIL_HOOK", hook)
    plan = ro.build_plan(world["root"], snap=snap)
    assert plan["blockers"] == []
    with pytest.raises(ro.RelayoutError, match="续跑出错"):
        ro.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True,
                 phone_tasks_confirmed=True)
    assert os.path.exists(_marker(world))          # 上一次写的标记留着
    monkeypatch.setattr(ro, "FAIL_HOOK", None)
    assert ro.verify(world["root"])["ok"]


def test_marker_with_new_files_blocks_on_resume(world, monkeypatch):
    snap = _stop_at_locked_done(world, monkeypatch)
    # 之后有东西往 output/ 写了新报告：对照表外多出一条要搬的
    _write(os.path.join(world["root"], "output", "技术洞察报告_新_20261202.md"), "新\n")
    plan = ro.build_plan(world["root"], snap=snap)
    assert any("标记" in b and "没搬" in b for b in plan["blockers"])
    assert os.path.exists(_marker(world))


def test_resume_keeps_older_rewritten_befores(world, monkeypatch):
    bkey = f"Spark/报告/简报/{BRIEF}"
    older = "e" * 64
    t = json.loads(_read(os.path.join(world["home"], "state", "vault-moves.json")))
    t["rewritten"][f"Spark/信息/简报/{BRIEF}"] = {"before": [older], "after": _sha(BRIEF_TEXT.encode())}
    _write(os.path.join(world["home"], "state", "vault-moves.json"), json.dumps(t, ensure_ascii=False))

    def hook(s):
        if s == "marker":
            raise ro._Crash()
    monkeypatch.setattr(ro, "FAIL_HOOK", hook)
    with pytest.raises(ro._Crash):
        _apply(world)
    first = vault_moves.load(vault_moves.moves_path())["rewritten"][bkey]
    assert first["before"] == [older, _sha(BRIEF_TEXT.encode())]
    monkeypatch.setattr(ro, "FAIL_HOOK", None)
    snap = ro.find_resumable(world["root"])
    ro.apply(world["root"], ro.build_plan(world["root"], snap=snap), trash_dir=world["trash"], check_server=False,
             skip_search_index=True, phone_tasks_confirmed=True)
    again = vault_moves.load(vault_moves.moves_path())["rewritten"][bkey]
    assert again == first


def test_broken_output_links_left_alone(tmp_path):
    root = str(tmp_path)
    _write(os.path.join(root, "output", "复盘", "在.md"), "x")
    pm = ro.build_pm([{"from": "output/复盘", "to": "Spark/报告/复盘", "alias": "prefix"}])
    ctx = ro.rv.LinkCtx(root, pm, {}, [], set())
    text = ("[[output/复盘/在]] [[output/复盘/不存在]] "
            "[o](obsidian://open?vault=v&file=output%2F%E5%A4%8D%E7%9B%98%2F%E6%B2%A1%E6%9C%89.md)")
    out, c = ro.rewrite_output_refs(text, ".md", pm, ctx)
    assert out.startswith("[[Spark/报告/复盘/在]] [[output/复盘/不存在]] ") and "file=output%2F" in out
    canvas = '{"file": "output/复盘/在.md", "x": "output/复盘/没有.md"}'
    out, c = ro.rewrite_output_refs(canvas, ".canvas", pm, ctx)
    assert out == '{"file": "Spark/报告/复盘/在.md", "x": "output/复盘/没有.md"}'
