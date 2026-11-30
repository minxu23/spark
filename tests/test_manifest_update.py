"""core/manifest.py 的短事务（docs/电脑端演进方案.md 决定 3）：update、reserve_row、release_row、keep_others。
两个进程同时加行的用例另起 python 进程，靠一个「开跑」文件同时放行。"""

import json
import os
import subprocess
import sys
import textwrap

import pytest

from core import manifest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _write(folder, data):
    os.makedirs(folder, exist_ok=True)
    with open(manifest.path(str(folder)), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def _row(vid, rank=1, **kw):
    row = {"rank": rank, "entry": {"id": vid, "title": vid}, "ok": True,
           "relative_path": f"transcripts/{vid}.md", "summary": None}
    row.update(kw)
    return row


# ---------------------------------------------------------------- update

def test_update_在磁盘上重读_别人的修改留下(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a")}})
    mine = manifest.load(folder)                       # 任务开始时读的
    _write(folder, {"entries": {"a": _row("a"), "b": _row("b", 2)}, "host_name": "别人"})

    def fn(m):
        m["entries"]["a"]["summary"] = {"tldr": "新"}
        return "结果"

    assert manifest.update(folder, fn, into=mine) == "结果"
    disk = manifest.load(folder)
    assert set(disk["entries"]) == {"a", "b"} and disk["host_name"] == "别人"
    assert disk["entries"]["a"]["summary"] == {"tldr": "新"}


def test_update_结果原地拷回调用方_entries对象不换(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a")}})
    mine = manifest.load(folder)
    alias = mine["entries"]
    _write(folder, {"entries": {"a": _row("a"), "b": _row("b", 2)}})
    manifest.update(folder, lambda m: m.update(content_type="series"), into=mine)
    assert mine["entries"] is alias
    assert set(alias) == {"a", "b"} and mine["content_type"] == "series"
    assert mine == manifest.load(folder)


def test_update_没改就不写(tmp_path, monkeypatch):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a")}})
    calls = []
    monkeypatch.setattr(manifest, "save", lambda *a, **k: calls.append(a))
    manifest.update(folder, lambda m: None)
    assert calls == []


def test_update_文件不在就写一份(tmp_path):
    folder = str(tmp_path / "new")
    os.makedirs(folder)
    manifest.update(folder, lambda m: None)
    assert manifest.load(folder) == {"entries": {}} and os.path.exists(manifest.path(folder))


def test_update_create为假_文件不在时照样调fn_但不写(tmp_path):
    folder = str(tmp_path / "new")
    os.makedirs(folder)
    seen = []
    got = manifest.update(folder, lambda m: (seen.append(json.dumps(m)), m["entries"].update(x=_row("x")), "r")[2],
                          create=False)
    assert got == "r" and seen == [json.dumps({"entries": {}})]
    assert not os.path.exists(manifest.path(folder))
    _write(folder, {"entries": {}})                       # 文件在：照常写
    manifest.update(folder, lambda m: m["entries"].update(x=_row("x")), create=False)
    assert manifest.load(folder)["entries"] == {"x": _row("x")}


def test_update_fn抛错什么都不写(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a")}})
    before = open(manifest.path(folder), encoding="utf-8").read()

    def fn(m):
        m["entries"].clear()
        raise RuntimeError("半路出错")

    with pytest.raises(RuntimeError):
        manifest.update(folder, fn)
    assert open(manifest.path(folder), encoding="utf-8").read() == before


def test_update_手填会议时间和删除标记仍以磁盘为准(tmp_path):
    folder = str(tmp_path)
    manual = {"start": "2026-10-13", "end": "2026-10-15", "source": "manual"}
    deleted = _row("d", 2, ok=False, deleted=True, deleted_path="x.md", relative_path=None, no_content=True)
    _write(folder, {"entries": {"d": deleted}, "event_dates": manual})

    def fn(m):
        m["event_dates"] = {"start": "2026-01-01", "end": "2026-01-02", "source": "agenda"}
        m["entries"]["d"] = _row("d", 2)          # 想把删掉的一篇盖回 ok
    manifest.update(folder, fn)
    disk = manifest.load(folder)
    assert disk["event_dates"] == manual
    assert disk["entries"]["d"]["deleted"] is True and disk["entries"]["d"]["ok"] is False


def test_update_同一个键后写的算数(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {}})
    manifest.update(folder, lambda m: m.update(host_name="甲"))
    manifest.update(folder, lambda m: m.update(host_name="乙"))
    assert manifest.load(folder)["host_name"] == "乙"


# ---------------------------------------------------------------- reserve_row / release_row

def _name(rank):
    return f"{rank:03d}_标题"


def test_reserve_row_新行写成占位行_合格且读取方不当做好的(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a", 1)}})
    res = manifest.reserve_row(folder, "n", entry={"id": "n", "title": "新", "url": "u", "duration": 5},
                               name=_name, subdir="transcripts")
    assert (res.rank, res.relative_path, res.created) == (2, "transcripts/002_标题.md", True)
    disk = manifest.load(folder)
    row = disk["entries"]["n"]
    assert manifest.is_reserved(row) and row["ok"] is False
    assert row["entry"] == {"id": "n", "title": "新", "url": "u", "duration": 0, "is_raw_session": False}
    assert manifest.problems({"entries": {"n": row}}, folder) == []
    # 书架（core/catalog）：文件已经写了、行还没写完时，这一行不上书架，文件也不当成未归档
    from core import catalog
    got = catalog.describe("show", "top", disk, ["transcripts/a.md", "transcripts/002_标题.md"])
    assert [i.id for i in got.items] == ["a"] and got.unfiled == []


def test_reserve_row_编号和文件名不跟磁盘上别人刚加的撞(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a", 1)}})
    # 任务开头算出的下一个编号是 2，这期间别人加了 rank 2、文件名也是 002_标题
    _write(folder, {"entries": {"a": _row("a", 1),
                                "x": _row("x", 2, relative_path="transcripts/002_标题.md")}})
    res = manifest.reserve_row(folder, "n", entry={"id": "n"}, rank=2, name=_name, subdir="transcripts")
    assert res.rank == 3 and res.relative_path == "transcripts/003_标题.md"
    res2 = manifest.reserve_row(folder, "m", entry={"id": "m"}, rank=4, name=lambda r: "002_标题",
                                subdir="transcripts")
    assert res2.rank == 4 and res2.relative_path == "transcripts/002_标题_2.md"


def test_reserve_row_指定编号照用_已有的行用自己的编号和文件名(tmp_path):
    folder = str(tmp_path)
    _write(folder, {"entries": {"a": _row("a", 7), "f": _row("f", 3, ok=False, relative_path=None)}})
    assert manifest.reserve_row(folder, "n", rank=7, fixed_rank=True).rank == 7
    res = manifest.reserve_row(folder, "a", rank=99, name=_name, subdir="transcripts")
    assert (res.rank, res.relative_path, res.created) == (7, "transcripts/a.md", False)
    res = manifest.reserve_row(folder, "f", name=_name, subdir="transcripts")
    assert (res.rank, res.relative_path, res.created) == (3, "transcripts/003_标题.md", False)
    row = manifest.load(folder)["entries"]["f"]
    assert row["relative_path"] == "transcripts/003_标题.md" and row["ok"] is False


def test_reserve_row_避开调用方给的已用名字(tmp_path):
    folder = str(tmp_path)
    res = manifest.reserve_row(folder, "n", name=_name, subdir="transcripts", taken={"001_标题"})
    assert res.relative_path == "transcripts/001_标题_2.md"


def test_release_row_占位行删掉_已有的行恢复原样(tmp_path):
    folder = str(tmp_path)
    failed = _row("f", 3, ok=False, error="上次失败")
    failed.pop("relative_path")
    _write(folder, {"entries": {"f": failed}})
    before = manifest.load(folder)
    r1 = manifest.reserve_row(folder, "n", name=_name, subdir="transcripts")
    r2 = manifest.reserve_row(folder, "f", name=_name, subdir="transcripts")
    manifest.release_row(folder, r1)
    manifest.release_row(folder, r2)
    assert manifest.load(folder) == before


def test_release_row_写完以后不动(tmp_path):
    folder = str(tmp_path)
    res = manifest.reserve_row(folder, "n", name=_name, subdir="transcripts")
    done = manifest.new_row(rank=res.rank, entry={"id": "n"}, ok=True, relative_path=res.relative_path)
    manifest.update(folder, lambda m: m["entries"].__setitem__("n", done))
    manifest.release_row(folder, res)
    assert manifest.load(folder)["entries"]["n"]["ok"] is True


_WORKER = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, {repo!r})
    from core import manifest
    folder, tag, go, n = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
    while not os.path.exists(go):
        time.sleep(0.001)
    for i in range(n):
        manifest.reserve_row(folder, f"{{tag}}-{{i}}", entry={{"id": f"{{tag}}-{{i}}"}}, rank=1,
                             name=lambda r: f"{{r:03d}}_同名", subdir="transcripts")
""")


def test_两个进程同时加行_编号和文件名都不撞(tmp_path):
    folder = str(tmp_path / "show")
    os.makedirs(folder)
    go = str(tmp_path / "go")
    script = _WORKER.format(repo=REPO)
    env = dict(os.environ)   # SPARK_SETTINGS_FILE 已由 conftest 指到临时目录：锁文件在那里
    procs = [subprocess.Popen([sys.executable, "-c", script, folder, tag, go, "25"], env=env, cwd=REPO)
             for tag in ("p", "q")]
    open(go, "w").close()
    for p in procs:
        assert p.wait(timeout=60) == 0
    rows = manifest.load(folder)["entries"]
    assert len(rows) == 50
    ranks = [r["rank"] for r in rows.values()]
    names = [r["relative_path"] for r in rows.values()]
    assert sorted(ranks) == list(range(1, 51))
    assert len(set(names)) == 50


# ---------------------------------------------------------------- keep_others

def test_keep_others_别人改的不归我管的键留下_我管的后写算数():
    base = {"rank": 1, "entry": {"id": "a", "title": "旧", "speakers": "x"}, "ok": False,
            "note_relative_path": "notes/a.md", "speech_checked_complete": 0.5}
    disk = {"rank": 1, "entry": {"id": "a", "title": "别人改的", "speakers": "y", "categories": ["c"]}, "ok": False,
            "summary": {"tldr": "别人"}, "note_relative_path": "notes/a.md", "speech_checked_complete": 0.9,
            "last_error": "别人"}
    new = {"rank": 1, "entry": {"id": "a", "title": "我的"}, "ok": True, "summary": {"tldr": "我"},
           "note_relative_path": "notes/a.md"}
    got = manifest.keep_others(new, disk, base, owned={"rank", "ok", "summary"}, owned_entry={"title"})
    assert got["summary"] == {"tldr": "我"} and got["ok"] is True          # 我管的：后写的算数
    assert got["speech_checked_complete"] == 0.9 and got["last_error"] == "别人"   # 别人改的留下
    assert got["entry"] == {"id": "a", "title": "我的", "speakers": "y", "categories": ["c"]}


def test_keep_others_别人没动的照我的_别人删掉的就删():
    base = {"rank": 1, "entry": {"id": "a"}, "speech_checked_complete": 0.5, "last_error": "x"}
    disk = {"rank": 1, "entry": {"id": "a"}, "speech_checked_complete": 0.5}
    new = {"rank": 1, "entry": {"id": "a"}, "last_error": "x"}
    got = manifest.keep_others(new, disk, base, owned={"rank"})
    assert "speech_checked_complete" not in got      # 别人没动、我重建时去掉了
    assert "last_error" not in got                   # 别人删了
    assert manifest.keep_others({"a": 1}, None, None, owned=()) == {"a": 1}


def test_settle_reserved_旧占位行改成普通失败行_编号文件名留着():
    old_style = {"rank": 5, "entry": {"id": "s9"}, "ok": False, "error": manifest.RESERVED_ERROR,
                 "relative_path": "transcripts/005_x.md", "updated_at": "T"}
    m = {"entries": {"s9": old_style, "a": _row("a", 1, ok=False, error="别的失败")}}
    assert manifest.settle_reserved(m) == 1
    row = m["entries"]["s9"]
    assert not manifest.is_reserved(row) and row["ok"] is False
    assert row["error"] == manifest.INTERRUPTED_ERROR
    assert (row["rank"], row["relative_path"]) == (5, "transcripts/005_x.md")
    assert row["entry"] == {"id": "s9", "title": "s9", "url": "", "duration": 0, "is_raw_session": False}
    assert m["entries"]["a"]["error"] == "别的失败"
    assert manifest.problems(m) == []
