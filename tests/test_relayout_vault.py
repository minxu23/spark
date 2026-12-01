"""tools/relayout_vault.py：笔记库分层搬家。全在临时笔记库 + 临时 SPARK_HOME 上跑，不调模型、不联网。"""

import hashlib
import json
import os
import sqlite3
import urllib.error

import pytest

from core import vault_moves
from tools import relayout_vault as rv

SPARK = "Spark"


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _manifest(folder, rows, **top):
    _write(os.path.join(folder, ".manifest.json"), json.dumps({"entries": rows, **top}, ensure_ascii=False))


def _row(eid, url, **paths):
    return {"rank": 1, "ok": True, "entry": {"id": eid, "url": url, "title": eid}, **paths}


NOTE_A16Z = ('---\n节目: "[[a16z - Videos]]"\n---\n\n# 一期\n\n见 [[a16z - Videos|a16z]]、[[a16z - Videos#节目总结]]、'
             '![[a16z - Videos]]、[[a16z - Videos.md]]。\n\n| 节目 | 备注 |\n|---|---|\n| [[a16z - Videos\\|播客]] | x |\n\n'
             '信息订阅：[[a16z]]。文字记录 [稿](../transcripts/t.md)。\n')
NOTE_DWARKESH = ('---\n节目: "[[Dwarkesh]]"\n---\n\n# 一期\n\n剪藏 [c](../../剪藏/c.md)，同节目 [s](../speech/s.md)，'
                 '[[Dwarkesh/notes/a]] 照样能开。\n')
JOT = ("# 随手记\n\n[[Spark/Dwarkesh/notes/a]]、[[Spark/a16z - Videos/notes/n|那期]]、[[a16z - Videos/notes/n]]、"
       "[[信息跟进/a16z/x]]、[[Spark/信息跟进/a16z/x.md]]、[[Dwarkesh]]、[[Spark/a16z/notes/old]]。\n"
       "[打开](obsidian://open?vault=v&file=Spark%2FDwarkesh%2Fnotes%2Fa.md)\n"
       "[绝对](Spark/Dwarkesh/speech/s.md)\n")
REPORT = ("# 报告\n\n| 来源文件夹 |\n|---|\n| Spark/硅谷101 - Videos/speech |\n| Spark/YC Starup School 2026/speech |\n"
          "| Spark/YC Starup School/speech |\n| Spark/信息跟进/a16z |\n| Spark/a16z/notes |\n"
          "[[Spark/Summit A/Keynote/speech/k]]\n")
DECK = '<script>const D = {"folder": "Spark/Dwarkesh/speech", "rel": "Spark/Dwarkesh/speech/s.md"};</script>\n'


@pytest.fixture
def world(tmp_path, monkeypatch):
    """一个老布局的小库：节目、改名节目、会议（带专题）、没写 content_type 的会议、信息订阅、根目录 a16z、剪藏、笔记、output。"""
    root = tmp_path / "vault"
    home = tmp_path / "home"
    trash = tmp_path / "trash"
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.delenv("SPARK_SEARCH_INDEX", raising=False)
    monkeypatch.setattr(rv, "FAIL_HOOK", None)
    sp = root / SPARK
    s = str(sp)
    # 节目
    d = os.path.join(s, "Dwarkesh")
    _manifest(d, {"a1": _row("a1", "https://youtu.be/aaaaaaaaaaa", note_relative_path="notes/a.md",
                              speech_relative_path="speech/s.md")}, content_type="series")
    _write(os.path.join(d, "Dwarkesh.md"), "# Dwarkesh\n\n> 来源：x\n")
    _write(os.path.join(d, "notes", "a.md"), NOTE_DWARKESH)
    _write(os.path.join(d, "speech", "s.md"), "整理稿\n")
    # 改名节目
    v = os.path.join(s, "a16z - Videos")
    _manifest(v, {"v1": _row("v1", "https://youtu.be/vvvvvvvvvvv", note_relative_path="notes/n.md",
                              relative_path="transcripts/t.md")}, content_type="series")
    _write(os.path.join(v, "a16z - Videos.md"), "# a16z - Videos\n\n> 来源：https://www.youtube.com/@a16z/videos\n")
    _write(os.path.join(v, "notes", "n.md"), NOTE_A16Z)
    _write(os.path.join(v, "transcripts", "t.md"), "文字记录\n")
    _write(os.path.join(v, ".cache", "subtitles", "v1.vtt"), "WEBVTT\n")
    g = os.path.join(s, "硅谷101 - Videos")
    _manifest(g, {}, content_type="series")
    _write(os.path.join(g, "硅谷101 - Videos.md"), "# 硅谷101 - Videos\n")
    y = os.path.join(s, "YC Starup School")
    _manifest(y, {}, content_type="series")
    _write(os.path.join(y, "YC Starup School.md"), "# YC Starup School\n")
    # 会议
    yc = os.path.join(s, "YC Starup School 2026")
    _manifest(yc, {}, content_type="summit")
    _write(os.path.join(yc, "YC Starup School 2026.md"), "# YC Starup School 2026\n\n[[YC Starup School]] 是另一个\n")
    sa = os.path.join(s, "Summit A")
    _manifest(sa, {}, content_type="summit")
    _manifest(os.path.join(sa, "Keynote"), {"k1": _row("k1", "u", speech_relative_path="speech/k.md")},
              content_type="summit")
    _write(os.path.join(sa, "Keynote", "speech", "k.md"), "演讲\n")
    _manifest(os.path.join(s, "All-In Davos 2026"), {}, event_dates=["2026-01-20"])
    # 信息订阅
    t = os.path.join(s, "信息跟进", "a16z")
    _manifest(t, {"e1": _row("e1", "https://a16z.com/1", relative_path="x.md"),
                  "e2": _row("e2", "https://a16z.com/2", relative_path="y.md")}, content_type="track")
    _write(os.path.join(t, "x.md"), "# 文章 x\n\n[[a16z]]\n")
    _write(os.path.join(t, "y.md"), "# 文章 y\n")
    _write(os.path.join(s, "信息跟进", "简报", "b.md"), "# 简报\n\n[x](../a16z/x.md)\n")
    # 根目录 a16z：两条都在 信息跟进/a16z 里（一条按 id，一条按链接）
    r = os.path.join(s, "a16z")
    _manifest(r, {"e1": _row("e1", "https://a16z.com/1", note_relative_path="notes/old.md"),
                  "zz": _row("zz", "https://a16z.com/2")}, content_type="series")
    _write(os.path.join(r, "notes", "old.md"), "# 旧\n\n[[a16z]]\n")
    # 剪藏、笔记、output
    _write(os.path.join(s, "剪藏", "c.md"), "# 剪藏\n")
    _write(os.path.join(s, "笔记", "j.md"), JOT)
    _write(str(root / "output" / "r.md"), REPORT)
    _write(str(root / "output" / "r.deck.html"), DECK)
    _write(str(root / "Untitled.canvas"), '{"nodes":[{"type":"file","file":"Spark/Dwarkesh/notes/a.md"}]}')
    _write(str(root / ".obsidian" / "workspace.json"), '{"file": "Spark/Dwarkesh/notes/a.md"}')
    # 索引
    _write(os.path.join(s, ".tags.json"), json.dumps({
        "version": 1, "aliases": {}, "kinds": {},
        "docs": {"Dwarkesh/notes/a.md": ["Agent"], "a16z - Videos/notes/n.md": ["VC"],
                 "a16z - Videos/a16z - Videos.md": ["VC"], "信息跟进/a16z/x.md": ["VC"], "剪藏/c.md": ["x"]},
        "sources": {"a16z - Videos": "a16z", "信息跟进/a16z": "a16z", "Dwarkesh": "D", "a16z": "a16z"}},
        ensure_ascii=False))
    _write(os.path.join(s, ".related.json"), json.dumps({"version": 1, "docs": {
        "Dwarkesh/notes/a.md": [{"p": "a16z - Videos/notes/n.md", "r": "共同"}, {"p": "剪藏/c.md", "r": "x"}]}},
        ensure_ascii=False))
    _write(os.path.join(s, "剪藏", ".edits.json"), json.dumps({
        "Spark/a16z - Videos/notes/n.md": [{"after": "a" * 64, "content": "c" * 64, "ancestors": []}],
        "Spark/信息跟进/a16z/gone.md": [{"deleted": ["d" * 64], "keys": [],
                                       "images": ["Spark/信息跟进/a16z/attachments/i.png"], "from": "phone"}],
        "Spark/剪藏/c.md": [{"after": "e" * 64, "content": "f" * 64}]}, ensure_ascii=False))
    _write(os.path.join(s, "剪藏", ".renames.json"), json.dumps({
        "renames": {"Spark/剪藏/old.md": "Spark/剪藏/c.md"},
        "rewritten": {"Spark/Dwarkesh/notes/a.md": {"before": ["1" * 64], "after": _sha(NOTE_DWARKESH)}}},
        ensure_ascii=False))
    # SPARK_HOME
    _write(str(home / "subscriptions.json"), json.dumps([
        {"id": "p1", "kind": "podcast", "name": "Dwarkesh", "folder": d, "output_dir": s, "ignored_ids": [],
         "auto_check": True, "url": "u1"},
        {"id": "p2", "kind": "podcast", "name": "a16z - Videos", "folder": v, "output_dir": s, "ignored_ids": [],
         "auto_check": True, "url": "u2"},
        {"id": "p3", "kind": "podcast", "name": "YC Startup School", "folder": y, "output_dir": s,
         "ignored_ids": [], "auto_check": True, "url": "u3"},
        {"id": "p4", "kind": "podcast", "name": "New Show", "folder": os.path.join(s, "New Show"), "output_dir": s,
         "ignored_ids": [], "auto_check": True, "url": "u4"},
        {"id": "t1", "kind": "track", "name": "a16z", "folder": t, "output_dir": s, "ignored_ids": [],
         "auto_check": True, "url": "u5"},
        {"id": "t2", "kind": "track", "name": "NotYet", "folder": os.path.join(s, "信息跟进", "NotYet"),
         "output_dir": s, "ignored_ids": [], "auto_check": True, "url": "u6"},
    ], ensure_ascii=False))
    key = lambda p: hashlib.sha256(os.path.realpath(p).encode()).hexdigest()[:24]  # noqa: E731
    kn = os.path.join(sa, "Keynote")
    _write(str(home / "state" / "pending_meetings.json"), json.dumps({
        key(kn): {"path": os.path.realpath(kn), "config": {"content_type": "summit", "summit_title": "Keynote",
                                                           "output_dir": os.path.realpath(sa)},
                  "entries": [], "updated_at": 1},
        key(yc): {"path": os.path.realpath(yc), "config": {"content_type": "summit",
                                                           "summit_title": "YC Starup School 2026",
                                                           "output_dir": os.path.realpath(s)},
                  "entries": [], "updated_at": 2}}, ensure_ascii=False))
    _write(str(home / "state" / "show-names.json"), json.dumps({
        "series:foo - videos": "a16z - Videos", "series:bar": "Dwarkesh", "track:baz": "信息跟进/a16z"},
        ensure_ascii=False))
    os.makedirs(str(home / "cable-staging" / "vault" / "Spark" / "Old Empty" / "notes"))
    _write(str(home / "cable-staging" / "vault" / "Spark" / "Dwarkesh" / "notes" / "a.md"), "x")
    os.makedirs(str(trash))
    return {"root": str(root), "spark": s, "home": str(home), "trash": str(trash)}


def _tree(*dirs, skip=("migrate-snapshots", ".spark-locks", "locks")):
    out = {}
    for base in dirs:
        for here, ds, fs in os.walk(base):
            ds[:] = [x for x in ds if x not in skip]
            rel_dir = os.path.relpath(here, base)
            out[f"{base}|{rel_dir}/"] = None
            for f in fs:
                if f.endswith(".lock"):
                    continue
                with open(os.path.join(here, f), "rb") as fh:
                    out[f"{base}|{rel_dir}/{f}"] = fh.read()
    return out


def _apply(world, **kw):
    plan = rv.build_plan(world["root"], snap=rv.find_resumable(world["root"]))
    assert plan["blockers"] == []
    return rv.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True, **kw)


def _check_done(world):
    """全部做完以后的样子。"""
    s, root, home = world["spark"], world["root"], world["home"]
    assert sorted(n for n in os.listdir(s) if not n.startswith(".")) == ["会议", "信息", "剪藏", "播客", "笔记"]
    assert sorted(os.listdir(os.path.join(s, "会议"))) == ["All-In Davos 2026", "Summit A", "YC Startup School 2026"]
    assert sorted(os.listdir(os.path.join(s, "播客"))) == ["Dwarkesh", "YC Startup School", "a16z Podcast", "硅谷101"]
    assert os.listdir(world["trash"]) == ["a16z"]
    pod = os.path.join(s, "播客", "a16z Podcast")
    assert not os.path.exists(os.path.join(pod, "a16z - Videos.md"))
    assert _read(os.path.join(pod, "a16z Podcast.md")).startswith("# a16z Podcast\n")
    assert os.path.isfile(os.path.join(pod, ".cache", "subtitles", "v1.vtt"))
    note = _read(os.path.join(pod, "notes", "n.md"))
    assert note == NOTE_A16Z.replace("a16z - Videos", "a16z Podcast")      # [[a16z]] 和同文件夹里的相对链接不碰
    dw = _read(os.path.join(s, "播客", "Dwarkesh", "notes", "a.md"))
    assert "[c](../../../剪藏/c.md)" in dw and "[s](../speech/s.md)" in dw and "[[Dwarkesh/notes/a]]" in dw
    jot = _read(os.path.join(s, "笔记", "j.md"))
    assert "[[Spark/播客/Dwarkesh/notes/a]]" in jot
    assert "[[Spark/播客/a16z Podcast/notes/n|那期]]" in jot
    assert "[[a16z Podcast/notes/n]]" in jot
    assert "[[信息/a16z/x]]" in jot and "[[Spark/信息/a16z/x.md]]" in jot
    assert "[[Dwarkesh]]" in jot and "[[Spark/a16z/notes/old]]" in jot     # 主页没改名、进了废纸篓的：不碰
    assert "file=Spark%2F%E6%92%AD%E5%AE%A2%2FDwarkesh%2Fnotes%2Fa.md" in jot
    assert "[绝对](Spark/播客/Dwarkesh/speech/s.md)" in jot
    rep = _read(os.path.join(root, "output", "r.md"))
    assert "Spark/播客/硅谷101/speech" in rep and "Spark/会议/YC Startup School 2026/speech" in rep
    assert "Spark/播客/YC Startup School/speech" in rep and "| Spark/信息/a16z |" in rep
    assert "Spark/a16z/notes" in rep and "[[Spark/会议/Summit A/Keynote/speech/k]]" in rep
    assert _read(os.path.join(root, "output", "r.deck.html")) == DECK.replace("Spark/Dwarkesh", "Spark/播客/Dwarkesh")
    assert "Spark/播客/Dwarkesh/notes/a.md" in _read(os.path.join(root, "Untitled.canvas"))
    assert _read(os.path.join(root, ".obsidian", "workspace.json")) == '{"file": "Spark/Dwarkesh/notes/a.md"}'
    assert _read(os.path.join(s, "会议", "YC Startup School 2026", "YC Startup School 2026.md")) == \
        "# YC Startup School 2026\n\n[[YC Startup School]] 是另一个\n"
    assert _read(os.path.join(s, "信息", "简报", "b.md")) == "# 简报\n\n[x](../a16z/x.md)\n"
    # 订阅
    subs = {x["id"]: x for x in _json(os.path.join(home, "subscriptions.json"))}
    assert subs["p1"]["folder"] == os.path.join(s, "播客", "Dwarkesh") and subs["p1"]["name"] == "Dwarkesh"
    assert subs["p2"]["folder"] == pod and subs["p2"]["name"] == "a16z Podcast"
    assert subs["p3"]["folder"] == os.path.join(s, "播客", "YC Startup School")
    assert subs["p4"]["folder"] == os.path.join(s, "播客", "New Show")
    assert subs["t1"]["folder"] == os.path.join(s, "信息", "a16z")
    assert subs["t2"]["folder"] == os.path.join(s, "信息", "NotYet")
    assert all(x["output_dir"] == s for x in subs.values())
    # 待续跑会议：键按新 realpath
    pend = _json(os.path.join(home, "state", "pending_meetings.json"))
    kn = os.path.realpath(os.path.join(s, "会议", "Summit A", "Keynote"))
    yc = os.path.realpath(os.path.join(s, "会议", "YC Startup School 2026"))
    k1 = hashlib.sha256(kn.encode()).hexdigest()[:24]
    k2 = hashlib.sha256(yc.encode()).hexdigest()[:24]
    assert set(pend) == {k1, k2}
    assert pend[k1]["path"] == kn and pend[k1]["config"]["output_dir"] == os.path.dirname(kn)
    assert pend[k2]["config"]["summit_title"] == "YC Startup School 2026"
    assert pend[k2]["config"]["output_dir"] == os.path.join(os.path.realpath(s), "会议")
    # 取名对照表
    assert _json(os.path.join(home, "state", "show-names.json")) == {
        "series:foo - videos": "播客/a16z Podcast", "series:bar": "播客/Dwarkesh", "track:baz": "信息/a16z"}
    # 剪藏修改记录、迁移记录
    edits = _json(os.path.join(s, "剪藏", ".edits.json"))
    assert set(edits) == {"Spark/播客/a16z Podcast/notes/n.md", "Spark/信息/a16z/gone.md", "Spark/剪藏/c.md"}
    assert edits["Spark/信息/a16z/gone.md"][0]["images"] == ["Spark/信息/a16z/attachments/i.png"]
    ren = _json(os.path.join(s, "剪藏", ".renames.json"))
    assert ren["renames"] == {"Spark/剪藏/old.md": "Spark/剪藏/c.md"}
    assert list(ren["rewritten"]) == ["Spark/播客/Dwarkesh/notes/a.md"]
    # 别名表
    table = _json(os.path.join(home, "state", "vault-moves.json"))
    assert _json(os.path.join(s, ".moves.json")) == table
    assert table["prefixes"]["Spark/信息跟进/"] == "Spark/信息/"
    assert table["prefixes"]["Spark/a16z - Videos/"] == "Spark/播客/a16z Podcast/"
    assert table["prefixes"]["Spark/YC Starup School 2026/"] == "Spark/会议/YC Startup School 2026/"
    assert table["prefixes"]["Spark/All-In Davos 2026/"] == "Spark/会议/All-In Davos 2026/"
    assert len(table["prefixes"]) == 8
    assert table["trashed"] == ["Spark/a16z/"]
    rw = table["rewritten"]
    n_rel = "Spark/播客/a16z Podcast/notes/n.md"
    assert rw[n_rel]["before"][0] == _sha(NOTE_A16Z) and rw[n_rel]["after"] == _sha(note)
    dw_rel = "Spark/播客/Dwarkesh/notes/a.md"
    assert rw[dw_rel]["before"] == [_sha(NOTE_DWARKESH), "1" * 64]     # 剪藏迁移记录里认的旧指纹也带上
    assert "output/r.md" in rw and "Spark/播客/a16z Podcast/a16z Podcast.md" in rw
    t = vault_moves.normalize(table)
    assert vault_moves.resolve_moved("Spark/a16z - Videos/notes/n.md", t) == n_rel
    assert vault_moves.trashed("Spark/a16z/notes/old.md", t)
    assert vault_moves.rewritten_from(n_rel, _sha(NOTE_A16Z), _sha(note), t)
    # 标签、相关推荐
    tags = _json(os.path.join(s, ".tags.json"))
    assert set(tags["docs"]) == {"播客/Dwarkesh/notes/a.md", "播客/a16z Podcast/notes/n.md",
                                 "播客/a16z Podcast/a16z Podcast.md", "信息/a16z/x.md", "剪藏/c.md"}
    assert tags["sources"] == {"播客/a16z Podcast": "a16z", "信息/a16z": "a16z", "播客/Dwarkesh": "D", "a16z": "a16z"}
    rel = _json(os.path.join(s, ".related.json"))
    assert rel["docs"] == {"播客/Dwarkesh/notes/a.md": [{"p": "播客/a16z Podcast/notes/n.md", "r": "共同"},
                                                      {"p": "剪藏/c.md", "r": "x"}]}
    # 数据线暂存：空文件夹删掉，有文件的留着
    staging = os.path.join(home, "cable-staging", "vault", "Spark")
    assert sorted(os.listdir(staging)) == ["Dwarkesh"]
    v = rv.verify(root)
    assert v["moves_left"] == 0 and v["unexpected_top"] == [] and v["old_prefix_left"] == {}
    assert (v["会议"], v["播客"]) == (3, 4)


def test_plan_is_read_only_and_counts(world):
    before = _tree(world["root"], world["home"])
    plan = rv.build_plan(world["root"])
    assert _tree(world["root"], world["home"]) == before
    assert plan["blockers"] == []
    assert plan["summary"] == {"会议": 3, "播客": 4, "改名": 5, "搬": 8, "已经搬过": 0, "废纸篓": 1, "已经进过废纸篓": 0}
    assert plan["containers"] == ["会议", "播客"]
    assert [m["from"] for m in plan["moves"]][-1] == "信息跟进"
    assert len(plan["subscriptions"]["changes"]) == 6
    assert [(c["name"], c["name_to"]) for c in plan["subscriptions"]["names"]] == [("a16z - Videos", "a16z Podcast")]
    assert plan["pending"]["changed"] == 2 and plan["show_names"]["changed"] == 3
    c = plan["rewrites"]["counts"]
    assert c["wiki_home"] == 7 and c["home_title"] == 4 and c["md_link"] == 2 and c["obsidian_uri"] == 1
    assert c["wiki_path"] == 6 and c["text_path"] == 7
    assert plan["edits"]["Spark/剪藏"] == {"keys": 2, "tombstones": 1, "images": 1}
    assert plan["clip_journal"]["Spark/剪藏"] == {"rewritten": 1}
    assert plan["indexes"][".tags.json docs"] == [4, 5]
    text = rv.format_plan(plan)
    assert "不能动手的问题：0 个" in text and "[wiki_home]" in text
    assert rv.main(["--vault", world["root"]]) == 0
    assert _tree(world["root"], world["home"]) == before


def test_full_apply(world, monkeypatch):
    from core import search_index
    db = os.path.join(world["home"], "search-index.sqlite")
    idx = search_index.SearchIndex(db, world["root"])
    idx.refresh()
    idx.close()
    monkeypatch.setenv("SPARK_SEARCH_INDEX", db)
    plan = rv.build_plan(world["root"])
    done = rv.apply(world["root"], plan, trash_dir=world["trash"], check_server=False)
    assert done["moved"] == 8 and done["trashed"] == 1 and done["homes_renamed"] == 4
    assert done["subscriptions"] == 6 and done["subscription_names"] == 1
    _check_done(world)
    con = sqlite3.connect(db)
    try:
        paths = [r[0] for r in con.execute("SELECT path FROM docs")]
    finally:
        con.close()
    assert "Spark/播客/Dwarkesh/notes/a.md" in paths and not any(p.startswith("Spark/Dwarkesh/") for p in paths)
    assert rv._snap_state(done["snapshot"])["phase"] == "done"
    # 重跑：没有要搬的，什么都不变
    after = _tree(world["root"])
    again = rv.build_plan(world["root"])
    assert again["blockers"] == [] and again["summary"]["搬"] == 0 and again["rewrites"]["items"] == []
    assert again["subscriptions"]["changes"] == []
    assert _tree(world["root"]) == after


@pytest.mark.parametrize("step", ["trash", "move", "moves", "homes", "rewrite", "subscriptions", "pending",
                                  "show_names", "clips", "moves_table"])
def test_failure_rolls_back_everything(world, monkeypatch, step):
    before = _tree(world["root"], world["home"])

    def hook(name):
        if name == step:
            raise OSError(f"注入的错误 {name}")
    monkeypatch.setattr(rv, "FAIL_HOOK", hook)
    with pytest.raises(rv.RelayoutError, match="全部撤回"):
        _apply(world)
    assert _tree(world["root"], world["home"]) == before
    assert os.listdir(world["trash"]) == []
    assert rv.find_resumable(world["root"]) is None
    # 撤回后照常能做完
    monkeypatch.setattr(rv, "FAIL_HOOK", None)
    _apply(world)
    _check_done(world)


@pytest.mark.parametrize("step", ["move", "homes", "rewrite", "subscriptions", "moves_table"])
def test_rerun_after_hard_stop(world, monkeypatch, step):
    def hook(name):
        if name == step:
            raise rv._Crash()
    monkeypatch.setattr(rv, "FAIL_HOOK", hook)
    with pytest.raises(rv._Crash):
        _apply(world)
    snap = rv.find_resumable(world["root"])
    assert snap
    monkeypatch.setattr(rv, "FAIL_HOOK", None)
    plan = rv.build_plan(world["root"], snap=snap)
    assert plan["blockers"] == [] and plan["resume"] == snap
    if step == "move":
        assert plan["summary"]["已经搬过"] == 1
    done = rv.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True)
    assert done["snapshot"] == snap
    _check_done(world)


def test_undo_snapshot_restores(world):
    before = _tree(world["root"], world["home"], skip=("migrate-snapshots", ".spark-locks", "locks", "cable-staging"))
    done = _apply(world)
    assert rv.undo_snapshot(done["snapshot"], check_server=False) == []
    assert _tree(world["root"], world["home"],
                 skip=("migrate-snapshots", ".spark-locks", "locks", "cable-staging")) == before
    assert os.listdir(world["trash"]) == []


def test_a16z_already_gone(world):
    import shutil
    shutil.move(os.path.join(world["spark"], "a16z"), os.path.join(world["trash"], "a16z"))
    plan = rv.build_plan(world["root"])
    assert plan["blockers"] == []
    assert plan["trash"] == [{"name": "a16z", "state": "gone"}]
    assert any("已经进过废纸篓" in n for n in plan["notes"])
    done = rv.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True)
    assert "trashed" not in done
    _check_done(world)


@pytest.mark.parametrize("answer", ["idle", "busy", "http500", "timeout", "garbage"])
def test_apply_requires_server_down(world, answer):
    """--apply 只在服务停着（ConnectionRefused）时做：开着（哪怕闲着）、出错、回答不对都拒绝。"""
    before = _tree(world["root"], world["home"])
    from core import paths

    def fetch():
        if answer == "http500":
            raise urllib.error.HTTPError("http://x", 500, "boom", None, None)
        if answer == "timeout":
            raise urllib.error.URLError(TimeoutError("timed out"))
        if answer == "garbage":
            return ["not", "a", "dict"]
        base = {"jobs": 0, "syncing": False, "phone_tasks": 0, "spark_home": paths.spark_home()}
        return {"idle": base, "busy": dict(base, jobs=1)}[answer]
    plan = rv.build_plan(world["root"])
    with pytest.raises(rv.RelayoutError, match="先停 Spark 服务"):
        rv.apply(world["root"], plan, trash_dir=world["trash"], fetch=fetch, skip_search_index=True)
    assert _tree(world["root"], world["home"]) == before


def test_server_down_is_ok(world):
    assert rv.require_server_down(lambda: None) == "Spark 服务没开着"
    plan = rv.build_plan(world["root"])
    rv.apply(world["root"], plan, trash_dir=world["trash"], fetch=lambda: None, skip_search_index=True)
    _check_done(world)


def test_blockers(world):
    s = world["spark"]
    # 进废纸篓的那份里有划线；新位置已经有东西；处理记录的路径跑出了文件夹；信息跟进/a16z 里没有的条目
    with open(os.path.join(s, "a16z", "notes", "old.md"), "a", encoding="utf-8") as f:
        f.write("\n==划线==\n")
    os.makedirs(os.path.join(s, "播客", "Dwarkesh"))
    _manifest(os.path.join(s, "YC Starup School"), {"b": _row("b", "u", note_relative_path="../剪藏/c.md")},
              content_type="series")
    m = _json(os.path.join(s, "a16z", ".manifest.json"))
    m["entries"]["new"] = _row("new", "https://a16z.com/new")
    _write(os.path.join(s, "a16z", ".manifest.json"), json.dumps(m))
    plan = rv.build_plan(world["root"])
    text = "\n".join(plan["blockers"])
    assert "用户写的东西" in text and "播客/Dwarkesh 已经有了" in text
    assert "跑出了文件夹" in text and "找不到" in text
    assert rv.main(["--vault", world["root"]]) == 1
    with pytest.raises(rv.RelayoutError, match="不能动手"):
        rv.apply(world["root"], plan, check_server=False)


def test_subscription_to_trash_blocks(world):
    subs = _json(os.path.join(world["home"], "subscriptions.json"))
    subs.append({"id": "x", "kind": "podcast", "name": "a16z", "folder": os.path.join(world["spark"], "a16z"),
                 "output_dir": world["spark"], "url": "u9", "ignored_ids": [], "auto_check": True})
    _write(os.path.join(world["home"], "subscriptions.json"), json.dumps(subs))
    plan = rv.build_plan(world["root"])
    assert any("要进废纸篓" in b for b in plan["blockers"])


def test_plan_changed_after_locks_stops(world):
    plan = rv.build_plan(world["root"])
    _write(os.path.join(world["spark"], "笔记", "k.md"), "[[a16z - Videos]]\n")
    before = _tree(world["root"], world["home"])
    with pytest.raises(rv.RelayoutError, match="不一样"):
        rv.apply(world["root"], plan, trash_dir=world["trash"], check_server=False, skip_search_index=True)
    assert _tree(world["root"], world["home"]) == before


# ---------------------------------------------------------------- 单元

def _ctx(root):
    pm = rv.PathMap({"Spark/old - Videos/": "Spark/播客/old/", "Spark/信息跟进/": "Spark/信息/",
                     "Spark/D/": "Spark/播客/D/"},
                    {"Spark/old - Videos/old - Videos.md": "Spark/播客/old/old.md"})
    return rv.LinkCtx(root, pm, {"old - Videos": "old"}, ["old - Videos", "信息跟进", "D"], {"gone"})


@pytest.mark.parametrize("src,dst", [
    ("[[old - Videos]]", "[[old]]"),
    ("[[old - Videos|别名]]", "[[old|别名]]"),
    ("[[old - Videos#标题|别名]]", "[[old#标题|别名]]"),
    ("| [[old - Videos\\|别名]] |", "| [[old\\|别名]] |"),
    ("![[old - Videos]]", "![[old]]"),
    ("[[old - Videos.md]]", "[[old.md]]"),
    ('节目: "[[old - Videos]]"', '节目: "[[old]]"'),
    ("[[old - Videos/old - Videos]]", "[[old/old]]"),
    ("[[Spark/old - Videos/notes/x]]", "[[Spark/播客/old/notes/x]]"),
    ("[[Spark/信息跟进/a/b|看]]", "[[Spark/信息/a/b|看]]"),
    ("[[信息跟进/a/b]]", "[[信息/a/b]]"),
    ("[[D/notes/x]]", "[[D/notes/x]]"),                 # 按路径结尾还能找到：不碰
    ("[[old - Videos 2]]", "[[old - Videos 2]]"),
    ("[[a16z]]", "[[a16z]]"),
    ("[[Spark/gone/x]]", "[[Spark/gone/x]]"),
])
def test_wiki_forms(tmp_path, src, dst):
    out, _c, _s = rv.rewrite_text(src, "笔记/j.md", "笔记/j.md", _ctx(str(tmp_path)))
    assert out == dst


def test_md_links_and_text_paths(tmp_path):
    root = str(tmp_path)
    _write(os.path.join(root, "Spark", "剪藏", "c d.md"), "x")
    _write(os.path.join(root, "Spark", "D", "speech", "s.md"), "x")
    ctx = _ctx(root)
    src = "[a](../../剪藏/c%20d.md#x) [b](../speech/s.md) [c](../../剪藏/没有.md) [d](https://x.y/Spark/D/z)"
    out, c, _ = rv.rewrite_text(src, "Spark/D/notes/n.md", "Spark/播客/D/notes/n.md", ctx)
    assert out == "[a](../../../剪藏/c%20d.md#x) [b](../speech/s.md) [c](../../剪藏/没有.md) [d](https://x.y/Spark/D/z)"
    assert c["md_link"] == 1
    out, c, _ = rv.rewrite_text("[a](<../../剪藏/c d.md>)", "Spark/D/notes/n.md", "Spark/播客/D/notes/n.md", ctx)
    assert out == "[a](<../../../剪藏/c d.md>)"
    # 文字路径只在 output/ 和 .canvas/.base 里换；别处的 Spark/… 文字不碰
    text = "Spark/D/speech、Spark/信息跟进/a、Spark/DD/x、Spark/D、xSpark/D/"
    out, c, _ = rv.rewrite_text(text, "output/r.md", "output/r.md", ctx)
    assert out == "Spark/播客/D/speech、Spark/信息/a、Spark/DD/x、Spark/播客/D、xSpark/D/"
    assert c["text_path"] == 3
    out, _c, _ = rv.rewrite_text(text, "Spark/剪藏/c.md", "Spark/剪藏/c.md", ctx)
    assert out == text
    for uri in ("obsidian://open?file=Spark%2FD%2Fx.md", "obsidian://open?vault=v&amp;file=Spark%2FD%2Fx.md"):
        out, c, _ = rv.rewrite_text(f"[o]({uri})", "笔记/j.md", "笔记/j.md", ctx)
        assert out == f"[o]({uri.replace('Spark%2FD', 'Spark%2F%E6%92%AD%E5%AE%A2%2FD')})" and c["obsidian_uri"] == 1


def test_edits_and_renames_rekey_merge():
    pm = rv.PathMap({"Spark/A/": "Spark/播客/A/"}, {})
    raw = {"Spark/A/x.md": [{"after": "1"}], "Spark/播客/A/x.md": [{"after": "2"}],
           "Spark/剪藏/y.md": [{"deleted": ["d"], "images": ["Spark/A/attachments/i.png", "Spark/剪藏/j.png"]}]}
    new, c = rv.edits_changes(raw, pm)
    assert new == {"Spark/播客/A/x.md": [{"after": "1"}, {"after": "2"}],
                   "Spark/剪藏/y.md": [{"deleted": ["d"], "images": ["Spark/播客/A/attachments/i.png", "Spark/剪藏/j.png"]}]}
    assert c == {"keys": 1, "images": 1}
    assert rv.edits_changes({"Spark/剪藏/y.md": []}, pm) == (None, {})
    new, c = rv.renames_changes({"Spark/A/old.md": "Spark/A/new.md"}, pm)   # 早先的平铺写法
    assert new == {"Spark/播客/A/old.md": "Spark/播客/A/new.md"} and c == {"renames": 1}
    new, c = rv.renames_changes({"renames": {}, "rewritten": {"Spark/A/x.md": {"before": [], "after": "a"}},
                                 "images": {"Spark/A/i.png": "Spark/剪藏/i.png"}}, pm)
    assert list(new["rewritten"]) == ["Spark/播客/A/x.md"] and new["images"] == {"Spark/播客/A/i.png": "Spark/剪藏/i.png"}


def test_show_names_update():
    pm = rv.PathMap({"Spark/a - Videos/": "Spark/播客/a Podcast/", "Spark/B/": "Spark/播客/B/"}, {})
    table = {"k1": "a - Videos", "k2": "B", "k3": "播客/C", "k4": "elsewhere/a - Videos", "k5": 3}
    new, n = rv.show_names_changes(table, pm, {"a - Videos": "a Podcast"})
    assert new == {"k1": "播客/a Podcast", "k2": "播客/B", "k3": "播客/C", "k4": "elsewhere/a Podcast", "k5": 3}
    assert n == 3


def test_path_map_longest_match():
    pm = rv.PathMap({"Spark/YC/": "Spark/播客/YC/", "Spark/YC 2026/": "Spark/会议/YC 2026/"},
                    {"Spark/YC/YC.md": "Spark/播客/YC/YC New.md"})
    assert pm.fwd("Spark/YC 2026/x") == "Spark/会议/YC 2026/x"
    assert pm.fwd("Spark/YC") == "Spark/播客/YC"
    assert pm.fwd("Spark/YC/YC.md") == "Spark/播客/YC/YC New.md"
    assert pm.rev("Spark/播客/YC/YC New.md") == "Spark/YC/YC.md"
    assert pm.fwd_spark("YC 2026/a.md") == "会议/YC 2026/a.md"
    assert pm.fwd_spark("剪藏/a.md") == "剪藏/a.md"


# ---------------------------------------------------------------- 撤回的安全规则

def test_undo_keeps_changes_made_after_apply(world):
    """搬家后用户改了一篇笔记、加了一个订阅、记了一条删除：--undo 不盖掉它们，列进没撤的清单。"""
    done = _apply(world)
    s, home = world["spark"], world["home"]
    note = os.path.join(s, "播客", "a16z Podcast", "notes", "n.md")
    _write(note, _read(note) + "\n==用户划线==\n")
    mine = _read(note)
    subs_path = os.path.join(home, "subscriptions.json")
    subs = _json(subs_path)
    subs.append({"id": "new", "kind": "track", "name": "新订阅", "folder": os.path.join(s, "信息", "新订阅"),
                 "output_dir": s, "url": "u-new", "ignored_ids": [], "auto_check": True})
    _write(subs_path, json.dumps(subs, ensure_ascii=False))
    subs_mine = _read(subs_path)
    edits_path = os.path.join(s, "剪藏", ".edits.json")
    edits = _json(edits_path)
    edits["Spark/剪藏/z.md"] = [{"deleted": ["9" * 64], "keys": []}]
    _write(edits_path, json.dumps(edits, ensure_ascii=False))
    edits_mine = _read(edits_path)
    failed = rv.undo_snapshot(os.path.basename(done["snapshot"]), check_server=False)   # 只写文件夹名也认
    joined = "\n".join(failed)
    assert len(failed) == 3
    assert "n.md" in joined and "subscriptions.json" in joined and ".edits.json" in joined
    # 文件夹挪回去了，用户改的那篇跟着回去、内容不动
    assert _read(os.path.join(s, "a16z - Videos", "notes", "n.md")) == mine
    assert _read(subs_path) == subs_mine and _read(edits_path) == edits_mine
    assert os.path.isdir(os.path.join(s, "信息跟进")) and not os.path.exists(os.path.join(s, "播客"))
    assert rv._snap_state(done["snapshot"])["phase"] == "undo_partial"
    assert rv.main(["--undo", done["snapshot"], "--no-server-check"]) == 1    # 再撤一次：还是这 3 处没动


def test_undo_rename_both_present_is_reported(world):
    done = _apply(world)
    s = world["spark"]
    os.makedirs(os.path.join(s, "Dwarkesh"))        # 旧位置又冒出一个同名文件夹
    failed = rv.undo_snapshot(done["snapshot"], check_server=False)
    assert any("Dwarkesh" in f and "都在" in f for f in failed)
    assert os.path.isdir(os.path.join(s, "播客", "Dwarkesh", "notes"))   # 新位置那份没动
    assert any("播客" in f and "不是空的" in f for f in failed)


def test_undo_half_done_trash(tmp_path):
    """记了目标路径、还没挪进废纸篓就被杀：撤回什么都不用做；挪进去了：挪回来。"""
    snap = str(tmp_path / "snap")
    j = rv.Journal(snap, 1)
    src, dst = str(tmp_path / "a16z"), str(tmp_path / "Trash" / "a16z")
    os.makedirs(src)
    j.add({"op": "trash", "src": src, "dst": dst})
    assert rv.undo_records(snap, j.records()) == []
    assert os.path.isdir(src)
    os.makedirs(os.path.dirname(dst))
    os.rename(src, dst)
    assert rv.undo_records(snap, j.records()) == []
    assert os.path.isdir(src) and not os.path.exists(dst)


def test_undo_snapshot_not_found(world):
    with pytest.raises(rv.RelayoutError, match="journal.jsonl"):
        rv.undo_snapshot("relayout-没有这个", check_server=False)
    assert rv.main(["--undo", "relayout-没有这个", "--no-server-check"]) == 1


def test_undo_requires_server_down(world):
    done = _apply(world)
    with pytest.raises(rv.RelayoutError, match="先停 Spark 服务"):
        rv.undo_snapshot(done["snapshot"], fetch=lambda: {"jobs": 0})


def test_tmp_files_cleaned_on_undo(world):
    done = _apply(world)
    subs_path = os.path.join(world["home"], "subscriptions.json")
    leftover = subs_path + ".relayout-" + "a" * 32 + ".tmp"
    other = subs_path + ".other-" + "a" * 32 + ".tmp"
    _write(leftover, "half")
    _write(other, "not ours")
    rv.undo_snapshot(done["snapshot"], check_server=False)
    assert not os.path.exists(leftover) and os.path.exists(other)


# ---------------------------------------------------------------- 文字路径套主页改名、代码里不改

def test_text_path_follows_home_rename(world):
    root = world["root"]
    line = "Spark/a16z - Videos/a16z - Videos.md 和 Spark/a16z - Videos/notes/n.md"
    want = "Spark/播客/a16z Podcast/a16z Podcast.md 和 Spark/播客/a16z Podcast/notes/n.md"
    _write(os.path.join(root, "output", "h.md"), f"| {line} |\n")
    _write(os.path.join(root, "x.canvas"), json.dumps({"file": "Spark/a16z - Videos/a16z - Videos.md",
                                                        "other": "Spark/a16z - Videos/notes/n.md"}))
    _write(os.path.join(root, "x.base"), f"filters:\n  - file.path == \"{line}\"\n")
    _apply(world)
    assert _read(os.path.join(root, "output", "h.md")) == f"| {want} |\n"
    assert _json(os.path.join(root, "x.canvas")) == {"file": "Spark/播客/a16z Podcast/a16z Podcast.md",
                                                     "other": "Spark/播客/a16z Podcast/notes/n.md"}
    assert _read(os.path.join(root, "x.base")) == f"filters:\n  - file.path == \"{want}\"\n"


def test_links_in_code_are_left_alone(tmp_path):
    ctx = _ctx(str(tmp_path))
    src = ("[[old - Videos]] `[[old - Videos]]` ``a `[[old - Videos]]` b``\n"
           "```\n[[old - Videos]]\nSpark/D/x\n```\n~~~md\n[[old - Videos]]\n~~~\n[[old - Videos|x]]\n")
    out, c, _ = rv.rewrite_text(src, "output/r.md", "output/r.md", ctx)
    assert out == src.replace("[[old - Videos]] `", "[[old]] `", 1).replace("[[old - Videos|x]]", "[[old|x]]")
    assert c["wiki_home"] == 2 and "text_path" not in c
