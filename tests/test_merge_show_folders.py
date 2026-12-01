"""tools/merge_show_folders.py：把几个节目文件夹并进一个。全在临时笔记库上跑，不调模型、不联网。"""

import json
import os

import pytest

from core import manifest as core_manifest, subscriptions_store, tags
from tools import merge_show_folders as msf

TARGET, PC, SINGLE = "YC Paper Club", "Paper Club", "Is AI Now Good YC Paper Club"


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _note(show, title, extra=""):
    return f'---\n节目: "[[{show}]]"\n---\n\n# {title}\n\n### 本期要点\n\n- 要点{extra}\n'


def _episode(folder, show, vid, day, title, *, updated, rank=1, note_extra=""):
    """一期：三份文件、一行。文件名按日期 + 标题，跟真库一样。"""
    rows = {}
    rel = {"relative_path": f"transcripts/{day}_{title}.md", "speech_relative_path": f"speech/{day}_{title}.md",
           "note_relative_path": f"notes/{day} {title}.md"}
    _write(os.path.join(folder, rel["relative_path"]), f"文字记录 {vid} {show}\n")
    _write(os.path.join(folder, rel["speech_relative_path"]), f"整理稿 {vid} {show}\n")
    _write(os.path.join(folder, rel["note_relative_path"]), _note(show, title, note_extra))
    rows[vid] = dict(rank=rank, ok=True, error=None, updated_at=updated,
                     entry={"id": vid, "title": f"{title} | YC Paper Club", "publish_date": day,
                            "url": f"https://www.youtube.com/watch?v={vid}"},
                     summary={"tldr": f"{title} 一句话", "body": "- 要点"}, **rel)
    return rows


def _save(folder, entries, **top):
    os.makedirs(folder, exist_ok=True)
    with open(core_manifest.path(folder), "w", encoding="utf-8") as f:
        json.dump({"entries": entries, "content_type": "series", **top}, f, ensure_ascii=False)


@pytest.fixture
def lib(tmp_path):
    """目标有 aaaaaaaaaaa、bbbbbbbbbbb；Paper Club 有 aaaaaaaaaaa（重复）和 ccccccccccc（新的，后写）；
    单集文件夹有 ccccccccccc（先写，带字幕缓存和日志）。"""
    root = tmp_path / "vault"
    spark = root / "Spark"
    t, p, s = str(spark / TARGET), str(spark / PC), str(spark / SINGLE)
    rows = _episode(t, TARGET, "aaaaaaaaaaa", "20260907", "Harness", updated="2026-09-24T15:00:00")
    rows.update(_episode(t, TARGET, "bbbbbbbbbbb", "20260820", "Data", updated="2026-09-24T15:00:00", rank=2))
    _save(t, rows, source_url="https://www.youtube.com/playlist?list=PLx", overall_summary="总结",
          summary_merged_ids=["aaaaaaaaaaa", "bbbbbbbbbbb"], topic_groups={"主题": ["aaaaaaaaaaa"]})
    _write(os.path.join(t, f"{TARGET}.md"), f"# {TARGET}\n\n> 来源：x\n")
    prow = _episode(p, PC, "aaaaaaaaaaa", "20260907", "Harness", updated="2026-12-01T16:06:00")
    prow.update(_episode(p, PC, "ccccccccccc", "20261108", "Cancer", updated="2026-12-01T15:58:00", rank=2))
    _save(p, prow)
    srow = _episode(s, SINGLE, "ccccccccccc", "20261108", "Cancer", updated="2026-11-23T16:34:00")
    srow["ccccccccccc"]["entry"]["publish_at"] = "2026-11-08T15:00:39+00:00"
    _save(s, srow, source_url="https://www.youtube.com/watch?v=ccccccccccc", overall_summary="单集总结")
    _write(os.path.join(s, ".cache", "subtitles", "ccccccccccc.en-orig.vtt"), "WEBVTT\n")
    _write(os.path.join(s, "logs", "task_1.log"), "log\n")
    tags.update(str(root), lambda d: d["docs"].update({
        f"{PC}/notes/20261108 Cancer.md": ["生物"], f"{SINGLE}/notes/20261108 Cancer.md": ["癌症"],
        f"{PC}/notes/20260907 Harness.md": ["Agent"], f"{TARGET}/notes/20260907 Harness.md": ["Agent"]}))
    return root


def _plan(root, **kw):
    return msf.build_plan(str(root / "Spark"), TARGET, [PC, SINGLE], **kw)


def _tree(root):
    out = {}
    for here, dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(here, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = fh.read()
    return out


def test_plan_counts_and_picks_newest_equal_copy(lib):
    plan = _plan(lib)
    assert plan["per_source"][PC] == {"rows": 2, "new": 1, "duplicate": 1, "kept": 1, "moves": 3, "collisions": 0}
    assert plan["per_source"][SINGLE] == {"rows": 1, "new": 1, "duplicate": 0, "kept": 0, "moves": 0, "collisions": 0}
    by = {e["id"]: e for e in plan["entries"]}
    assert by["aaaaaaaaaaa"]["keep"] == TARGET and "已经在目标里" in by["aaaaaaaaaaa"]["why"]
    assert by["ccccccccccc"]["keep"] == PC and "最后写的" in by["ccccccccccc"]["why"]
    assert plan["after_count"] == 3 and not plan["blockers"]
    kinds = sorted(m["kind"] for m in plan["moves"])
    assert kinds == ["cache", "file", "file", "file", "log"]   # 字幕缓存取自单集文件夹（扔掉的那份）
    assert plan["note_fixes"] == [{"path": f"{TARGET}/notes/20261108 Cancer.md", "from": f"[[{PC}]]",
                                   "to": f"[[{TARGET}]]"}]


def test_plan_matches_duplicate_by_video_url(lib):
    p = str(lib / "Spark" / PC)
    m = core_manifest.load(p)
    row = m["entries"].pop("aaaaaaaaaaa")
    row["entry"]["id"] = "other-id"
    m["entries"]["other-id"] = row
    _save(p, m["entries"])
    plan = _plan(lib)
    assert plan["per_source"][PC]["duplicate"] == 1
    assert {e["id"] for e in plan["entries"]} == {"aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"}


def test_keep_option_overrides_choice(lib):
    plan = _plan(lib, keep={"ccccccccccc": SINGLE})
    assert {e["id"]: e["keep"] for e in plan["entries"]}["ccccccccccc"] == SINGLE
    assert plan["per_source"][SINGLE]["moves"] == 3


def test_collision_blocks_apply(lib):
    t = str(lib / "Spark" / TARGET)
    _write(os.path.join(t, "speech", "20261108_Cancer.md"), "别的内容\n")
    plan = _plan(lib)
    assert plan["per_source"][PC]["collisions"] == 1
    assert any("撞名" in b for b in plan["blockers"])
    before = _tree(lib)
    with pytest.raises(msf.MergeError):
        msf.apply_plan(str(lib), plan, trash=lambda p: p, check_server=False, skip_related=True)
    assert _tree(lib) == before


def test_annotated_copy_wins_and_annotated_loser_blocks(lib):
    marked = "\n\n这里==划了一句==\n"
    _write(os.path.join(lib / "Spark" / SINGLE, "notes", "20261108 Cancer.md"), _note(SINGLE, "Cancer", marked))
    plan = _plan(lib)
    assert {e["id"]: e["keep"] for e in plan["entries"]}["ccccccccccc"] == SINGLE   # 有划线的那份留下
    assert not plan["blockers"]
    _write(os.path.join(lib / "Spark" / PC, "notes", "20261108 Cancer.md"), _note(PC, "Cancer", marked))
    plan = _plan(lib)   # 两份都有划线：留后写的，扔掉的那份有划线，不能动手
    assert any("划线" in b for b in plan["blockers"])
    # 重复的一期在来源里有划线、目标里没有：要换掉目标里的文件，也不能动手
    _write(os.path.join(lib / "Spark" / PC, "notes", "20260907 Harness.md"), _note(PC, "Harness", marked))
    assert any("替掉目标" in b for b in _plan(lib)["blockers"])


def test_dry_run_changes_nothing(lib, capsys):
    before = _tree(lib)
    rc = msf.main(["--vault", str(lib), "--target", TARGET, "--source", PC, "--source", SINGLE])
    assert rc == 0
    assert "| Paper Club | 2 | 1 | 1 | 1 | 3 | 0 |" in capsys.readouterr().out
    assert _tree(lib) == before


def _sub_in(folder):
    sub = subscriptions_store.add(url="https://www.youtube.com/playlist?list=PLx", name="YC Paper Club",
                                  category="Podcast", output_dir=os.path.dirname(folder), source_type="youtube",
                                  kind="podcast")
    subscriptions_store.update(sub["id"], {"folder": folder})
    return sub["id"]


def _apply(lib, plan, trash_dir, **kw):
    return msf.apply_plan(str(lib), plan, trash=lambda p: msf.move_aside(p, str(trash_dir)),
                          check_server=False, skip_related=True, **kw)


def test_apply_merges_moves_trashes_and_repoints(lib, tmp_path):
    spark = lib / "Spark"
    sid = _sub_in(str(spark / PC))
    trash = tmp_path / "trash"
    done = _apply(lib, _plan(lib, cover=(sid,)), trash)
    assert done["rows_added"] == 1 and done["moved"] == 5 and done["notes_fixed"] == 1
    assert done["subscriptions"] == [sid]
    assert sorted(os.listdir(trash)) == [SINGLE, PC]
    assert sorted(os.listdir(spark)) == [".tags.json", TARGET]

    t = str(spark / TARGET)
    m = core_manifest.load(t)
    assert core_manifest.problems(m, t) == []
    row = m["entries"]["ccccccccccc"]
    assert row["rank"] == 3 and row["updated_at"] == "2026-12-01T15:58:00"
    assert row["entry"]["publish_at"] == "2026-11-08T15:00:39+00:00"   # 从扔掉的副本补上的
    for k in core_manifest.PATH_KEYS:
        if row.get(k):
            assert os.path.isfile(os.path.join(t, row[k]))
    with open(os.path.join(t, row["relative_path"]), encoding="utf-8") as f:
        assert PC in f.read()   # 留的是 Paper Club 那份
    # 顶层总结相关的键不动：新的一期下次节目更新时并进总结
    assert m["summary_merged_ids"] == ["aaaaaaaaaaa", "bbbbbbbbbbb"] and m["overall_summary"] == "总结"
    assert m["source_url"] == "https://www.youtube.com/playlist?list=PLx"
    with open(os.path.join(t, "notes", "20261108 Cancer.md"), encoding="utf-8") as f:
        assert f.read().split("\n")[1] == f'节目: "[[{TARGET}]]"'
    assert os.path.isfile(os.path.join(t, ".cache", "subtitles", "ccccccccccc.en-orig.vtt"))
    assert os.path.isfile(os.path.join(t, "logs", "task_1.log"))
    with open(os.path.join(t, f"{TARGET}.md"), encoding="utf-8") as f:
        index = f.read()
    assert "共 3 期" in index and "Cancer" in index

    # 标签：扔掉那份的并到留下的那份上（并集）
    docs = tags.load(str(lib))["docs"]
    assert docs[f"{TARGET}/notes/20261108 Cancer.md"] == ["生物", "癌症"]
    assert docs[f"{TARGET}/notes/20260907 Harness.md"] == ["Agent"]
    assert not [k for k in docs if k.startswith((PC + "/", SINGLE + "/"))]
    assert done["tags_merged"] == 3 and done["tags_dropped"] == 0
    assert subscriptions_store.get(sid)["folder"] == t

    # 重跑：来源都不在了，跳过，什么都不用做
    again = _plan(lib, cover=(sid,))
    assert again["gone"] == [PC, SINGLE] and not again["blockers"] and not again["moves"]


def test_subscription_left_in_source_blocks(lib, tmp_path):
    sid = _sub_in(str(lib / "Spark" / PC))
    plan = _plan(lib)
    assert [h["id"] for h in plan["subscriptions"]] == [sid]
    assert any(sid in b and "--subscription" in b for b in plan["blockers"])
    assert not _plan(lib, cover=(sid,))["blockers"]
    assert any("没有这条订阅" in b for b in _plan(lib, cover=(sid, "nope"))["blockers"])
    before = _tree(lib)
    with pytest.raises(msf.MergeError):
        _apply(lib, plan, tmp_path / "trash")
    assert _tree(lib) == before


def test_failure_midway_rolls_back_then_rerun_works(lib, tmp_path):
    spark = lib / "Spark"
    sid = _sub_in(str(spark / PC))
    before = _tree(lib)
    calls = []

    def flaky(p):
        calls.append(p)
        if len(calls) == 2:
            raise OSError("废纸篓满了")
        return msf.move_aside(p, str(tmp_path / "trash"))

    with pytest.raises(msf.MergeError, match="已经全部撤回"):
        msf.apply_plan(str(lib), _plan(lib, cover=(sid,)), trash=flaky, check_server=False, skip_related=True)
    assert _tree(lib) == before   # 文件、笔记文件头、处理记录、标签都跟动手前一样
    assert os.listdir(tmp_path / "trash") == []   # 第一个进了废纸篓的已经挪回来
    assert subscriptions_store.get(sid)["folder"] == str(spark / PC)
    assert not os.path.exists(spark / TARGET / ".cache" / "subtitles")   # 自己建的空文件夹也拆了

    done = _apply(lib, _plan(lib, cover=(sid,)), tmp_path / "trash2")
    assert done["rows_added"] == 1 and len(core_manifest.load(str(spark / TARGET))["entries"]) == 3


def test_rerun_after_crash_treats_moved_files_as_done(lib, tmp_path):
    """上一次被强行停下：文件已经挪进目标、处理记录还没有这一行。重跑时当成已经搬过。"""
    spark = lib / "Spark"
    for sub in ("transcripts/20261108_Cancer.md", "notes/20261108 Cancer.md"):
        os.makedirs(os.path.dirname(spark / TARGET / sub), exist_ok=True)
        os.rename(spark / PC / sub, spark / TARGET / sub)
    plan = _plan(lib)
    assert not plan["blockers"]
    states = {m["to"].split("/", 1)[1]: m["state"] for m in plan["moves"] if m["kind"] == "file"}
    assert states["transcripts/20261108_Cancer.md"] == "already"
    assert states["speech/20261108_Cancer.md"] == "move"
    assert {e["id"]: e["keep"] for e in plan["entries"]}["ccccccccccc"] == PC
    done = _apply(lib, plan, tmp_path / "trash")
    assert done["already"] == 2 and done["rows_added"] == 1


def test_server_check_refuses_unless_connection_refused(lib, monkeypatch):
    from core import paths
    good = {"jobs": 0, "syncing": False, "phone_tasks": False, "spark_home": paths.spark_home()}
    assert "没有任务" in msf.check_activity(lambda: good)
    assert "没开" in msf.check_activity(lambda: None)
    for bad in ({**good, "jobs": 1}, {**good, "syncing": True}, {**good, "spark_home": "/elsewhere"}, ["x"]):
        with pytest.raises(msf.MergeError):
            msf.check_activity(lambda bad=bad: bad)

    def raiser(exc):
        def urlopen(*a, **k):
            raise exc
        return urlopen

    import io
    import urllib.error
    monkeypatch.setattr(msf.urllib.request, "urlopen", raiser(urllib.error.URLError(ConnectionRefusedError())))
    assert msf.fetch_activity() is None
    for exc in (urllib.error.HTTPError(msf.SERVER_ACTIVITY, 500, "boom", {}, io.BytesIO(b"")),
                urllib.error.URLError(TimeoutError("timed out")), TimeoutError("timed out")):
        monkeypatch.setattr(msf.urllib.request, "urlopen", raiser(exc))
        with pytest.raises(msf.MergeError, match="问不到"):
            msf.check_activity()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(msf.urllib.request, "urlopen", lambda *a, **k: Resp(b"<html>"))
    with pytest.raises(msf.MergeError, match="问不到"):
        msf.check_activity()   # 坏 JSON
    before = _tree(lib)
    with pytest.raises(msf.MergeError):
        msf.apply_plan(str(lib), _plan(lib), trash=lambda p: p, skip_related=True)
    assert _tree(lib) == before


def test_server_rechecked_after_locks(lib):
    from core import paths
    answers = [{"jobs": 0, "syncing": False, "phone_tasks": False, "spark_home": paths.spark_home()},
               {"jobs": 1}]
    before = _tree(lib)
    with pytest.raises(msf.MergeError, match="1 个任务"):
        msf.apply_plan(str(lib), _plan(lib), trash=lambda p: p, skip_related=True, fetch=lambda: answers.pop(0))
    assert _tree(lib) == before


def test_front_matter_flags_count_as_user_marks(lib):
    assert msf.user_marks('---\nstarred: true\nlater: "2026-11-01T10:00:00+00:00"\npinned: false\n---\n正文') == 2
    assert msf.user_marks("---\nlater: \n---\n正文 starred: true") == 0
    _write(os.path.join(lib / "Spark" / SINGLE, "notes", "20261108 Cancer.md"),
           '---\n节目: "[[x]]"\nstarred: true\n---\n\n# Cancer\n')
    _write(os.path.join(lib / "Spark" / PC, "notes", "20261108 Cancer.md"),
           '---\n节目: "[[x]]"\nlater: "2026-11-01"\n---\n\n# Cancer\n')
    assert any("用户写的东西" in b for b in _plan(lib)["blockers"])


def test_sources_with_different_ids_same_video_are_one_entry(lib):
    s = str(lib / "Spark" / SINGLE)
    m = core_manifest.load(s)
    row = m["entries"].pop("ccccccccccc")
    row["entry"]["id"] = "rss-guid-1"
    m["entries"]["rss-guid-1"] = row
    _save(s, m["entries"])
    plan = _plan(lib)
    assert plan["after_count"] == 3
    entry = {e["id"]: e for e in plan["entries"]}["ccccccccccc"]
    assert [c["folder"] for c in entry["candidates"]] == [PC, SINGLE]


def test_path_escaping_folder_blocks(lib):
    p = str(lib / "Spark" / PC)
    m = core_manifest.load(p)
    m["entries"]["ccccccccccc"]["speech_relative_path"] = "../../outside.md"
    _save(p, m["entries"])
    _write(str(lib / "outside.md"), "x")
    assert any("跑出了文件夹" in b for b in _plan(lib)["blockers"])


def test_target_notes_with_old_show_name_get_fixed(lib):
    t = str(lib / "Spark" / TARGET)
    _write(os.path.join(t, "notes", "20260820 Data.md"), _note(PC, "Data"))
    fixes = {f["path"] for f in _plan(lib)["note_fixes"]}
    assert f"{TARGET}/notes/20260820 Data.md" in fixes


def test_scan_links_classifies(lib):
    root = lib
    _write(str(root / "output" / "r.md"),
           f"[a](<Spark/{PC}/notes/20261108 Cancer.md>)\n"
           f"| Spark/{PC}/speech |\n"
           f"[gone](Spark/{PC}/notes/20200101 Old.md)\n"
           f"[fine](Spark/{TARGET}/notes/20260907 Harness.md)\n"
           f"[[20260907 Harness]]\n")
    links = msf.scan_links(str(root), str(root / "Spark"), _plan(lib))[PC]
    assert (links["breaks"], links["folder_mention"], links["already_broken"], links["still_resolves"]) == (1, 1, 1, 1)
    fix = [s["fix"] for s in links["samples"] if s["kind"] == "breaks"]
    assert fix == [f"{TARGET}/notes/20261108 Cancer.md"]


def test_scan_indexes_counts_path_keys(lib):
    out = msf.scan_indexes(str(lib), str(lib / "Spark"), _plan(lib))
    assert out[".tags.json"] == {"keys": 3, "values": 0}
