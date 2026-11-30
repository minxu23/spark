"""B6 第 4 小批的验收：其余写入方改成短事务，已经是短事务的统一走 core.manifest.update，行为不变。

「别的写入方」插在写入方第一次碰这份处理记录的地方（_other_writer_at_first_access）：
- 不拿锁读记录（core.manifest.load）之后：旧写法读完、存之前别人写了，存的时候会冲掉；
- 拿处理记录的锁之前：拿锁重读再改的写法（update，或旧的锁内读改写），别人写的在它读之前，留下。
插进去的写直接调 core.manifest.update，不用线程、不靠 sleep。
"""

import contextlib
import json
import os
from unittest import mock

import pytest

from apps.summit2md import pipeline, recording_organizer as organizer, redo_speech, server, tracking
from apps.summit2md.tests.test_recording_organizer import fixture as organizer_fixture
from apps.summit2md.tests.test_short_transactions import _disk, _other_row, _write
from core import feed_ledger, manifest as core_manifest, remote_tasks


PROBE = "_probe"


@contextlib.contextmanager
def _other_writer_at_first_access(folder, hook):
    """hook() 在写入方第一次碰 folder 这份记录时执行一次：不拿锁读（load）之后，或者拿这把锁之前，哪个先到算哪个。
    之后每到这样的地方，再插一行探针（_probe1、_probe2…，rank 0、ok 假）：写入方先不拿锁读过一遍、后面又读一遍再整份存的，
    也认得出来。结束时探针行都得还在。"""
    real_lock, real_load = core_manifest.manifest_lock, core_manifest.load
    key = core_manifest.lock_key(str(folder))
    state = {"fired": 0, "busy": False}

    def held() -> bool:
        lock = core_manifest._LOCKS.get(key)
        return lock is not None and lock.depth > 0

    def fire(f) -> None:
        if state["busy"] or core_manifest.lock_key(str(f)) != key:
            return
        state["busy"] = True          # 插进去的写自己也拿锁、读记录：那时不再插
        try:
            state["fired"] += 1
            n = state["fired"]
            if n == 1:
                hook()
            core_manifest.update(str(folder), lambda m: m["entries"].__setitem__(
                f"{PROBE}{n}", {"rank": 0, "entry": {"id": f"{PROBE}{n}"}, "ok": False}), create=False)
        finally:
            state["busy"] = False

    @contextlib.contextmanager
    def lock(f):
        if not held():
            fire(f)
        with real_lock(f):
            yield

    def load(f):
        was_held = held()
        got = real_load(f)
        if not was_held:
            fire(f)
        return got

    with mock.patch.object(core_manifest, "manifest_lock", lock), mock.patch.object(core_manifest, "load", load):
        yield state
    assert state["fired"], "写入方没碰这份记录"
    if os.path.exists(core_manifest.path(str(folder))):
        rows = real_load(str(folder))["entries"]
        probes = {k for k in rows if k.startswith(PROBE)}
        assert probes == {f"{PROBE}{n}" for n in range(1, state["fired"] + 1)}, probes


def _hook(folder, *, other="other", same=None, add="added"):
    """别处的写：另一行改字段、同一行改写入方不管的字段、加一行。"""
    def hook():
        def fn(m):
            m["entries"][other]["summary"] = {"tldr": "别处刚改的", "body": ""}
            if same:
                m["entries"][same]["speech_checked_complete"] = 0.8
            m["entries"][add] = _other_row(add, 90, f"{add}.md")
            m["custom_topic_labels"] = {"k": "别处"}
        core_manifest.update(str(folder), fn)
    return hook


def _assert_hook(folder, *, other="other", same=None, add="added"):
    disk = _disk(folder)
    rows = disk["entries"]
    assert rows[other]["summary"]["tldr"] == "别处刚改的"
    if same:
        assert rows[same]["speech_checked_complete"] == 0.8
    assert rows[add] == _other_row(add, 90, f"{add}.md")
    assert disk["custom_topic_labels"] == {"k": "别处"}
    return disk


# ---------------------------------------------------------------- pipeline：主题分组回填、手选议题的标题

def test_主题分组回填_解析总结文件时别处在写_都留下(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {"other": _other_row("other", 1), "s1": _other_row("s1", 2)}})
    def parse(*a, **k):
        _hook(out, same="s1")()
        return {"主题甲": ["s1"]}

    with mock.patch.object(pipeline, "_parse_topic_index_from_readme", side_effect=parse):
        got = pipeline.list_topic_groups(str(out))
    disk = _assert_hook(out, same="s1")
    assert disk["topic_groups"] == {"主题甲": ["s1"]}
    assert got[0]["name"] == "主题甲"


def test_主题分组回填_别处这期间已经写了分组_不盖(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {"s1": _other_row("s1", 2)}})

    def parse(*a, **k):
        core_manifest.update(str(out), lambda m: m.update(topic_groups={"别处的": ["s1"]}))
        return {"主题甲": ["s1"]}

    with mock.patch.object(pipeline, "_parse_topic_index_from_readme", side_effect=parse):
        pipeline.list_topic_groups(str(out))
    assert _disk(out)["topic_groups"] == {"别处的": ["s1"]}


def test_手选议题的标题_别处在写_都留下_只写这一项(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {"other": _other_row("other", 1)}, "custom_topic_labels": {"旧": "旧标题"}})

    def hook():
        _hook(out)()
        core_manifest.update(str(out), lambda m: m["custom_topic_labels"].update({"旧": "别处改的"}))

    with _other_writer_at_first_access(out, hook):
        pipeline._remember_custom_label(str(out), ["b", "a"], "我的标题")
    disk = _disk(out)
    assert disk["entries"]["other"]["summary"]["tldr"] == "别处刚改的" and "added" in disk["entries"]
    assert disk["custom_topic_labels"] == {"k": "别处", "旧": "别处改的", "a,b": "我的标题"}


# ---------------------------------------------------------------- server：起会议批次建空记录

def test_建空记录_别处这期间已经建了_不盖(tmp_path):
    out = tmp_path / "Conf" / "Track"
    os.makedirs(out)

    def hook():
        core_manifest.update(str(out), lambda m: m["entries"].__setitem__("x", _other_row("x", 1)))

    with _other_writer_at_first_access(out, hook):
        server._init_manifest(str(out), {"content_type": "summit", "collection": {"c": 1}, "source_url": "u"})
    disk = _disk(out)
    assert disk["entries"]["x"] == _other_row("x", 1) and "content_type" not in disk


def test_建空记录_没有时建一份(tmp_path):
    out = tmp_path / "Conf"
    os.makedirs(out)
    server._init_manifest(str(out), {"content_type": "summit", "collection": {"c": 1}, "source_url": "u"})
    with open(core_manifest.path(str(out)), encoding="utf-8") as f:
        assert list(json.load(f)) == ["entries", "content_type", "collection", "source_url"]
    assert _disk(out) == {"entries": {}, "content_type": "summit", "collection": {"c": 1}, "source_url": "u"}


# ---------------------------------------------------------------- redo_speech.mark_complete

def test_记成核对过完整_别处在写_都留下(tmp_path):
    out = tmp_path / "Show"
    row = _other_row("e1", 1, "transcripts/e1.md", speech_relative_path="speech/e1.md")
    _write(out, {"entries": {"other": _other_row("other", 2), "e1": row}})
    item = {"show_dir": str(out), "row": dict(row), "coverage": 0.93333}
    hook = _hook(out)

    def both():
        hook()
        core_manifest.update(str(out), lambda m: m["entries"]["e1"].update(summary={"tldr": "同一行别处改的"}))

    with _other_writer_at_first_access(out, both):
        redo_speech.mark_complete(item)
    disk = _assert_hook(out)
    assert disk["entries"]["e1"][redo_speech.CHECKED_KEY] == 0.9333
    assert disk["entries"]["e1"]["summary"] == {"tldr": "同一行别处改的"}


def test_记成核对过完整_找不到这一集_什么都不写(tmp_path):
    out = tmp_path / "Show"
    _write(out, {"entries": {"other": _other_row("other", 2)}})
    before = open(core_manifest.path(str(out)), encoding="utf-8").read()
    with pytest.raises(KeyError):
        redo_speech.mark_complete({"show_dir": str(out), "row": {"speech_relative_path": "speech/none.md"},
                                   "coverage": 1.0})
    assert open(core_manifest.path(str(out)), encoding="utf-8").read() == before
    with pytest.raises(KeyError):          # 没有处理记录：不新建
        redo_speech.mark_complete({"show_dir": str(tmp_path / "None"), "row": {}, "coverage": 1.0})
    assert not os.path.exists(core_manifest.path(str(tmp_path / "None")))


# ---------------------------------------------------------------- recording_organizer._write_metadata

def test_整理会议目录_挪文件期间别处改了大会目录的记录_都留下(tmp_path):
    root, data = organizer_fixture(tmp_path)
    plan = organizer.plan(data, tmp_path)

    def other(m):
        m["entries"]["z1xRELMKzrA"]["speech_checked_complete"] = 0.7     # 同一行整理不管的字段
        m["entries"]["z1xRELMKzrA"]["summary"] = {"tldr": "别处刚改的", "body": ""}
        m["custom_topic_labels"] = {"k": "别处"}                          # 整理不管的顶层键

    core_manifest.update(str(root), other)
    organizer.apply(plan, tmp_path / "backup")
    disk = _disk(root)
    row = disk["entries"]["z1xRELMKzrA"]
    assert row["speech_relative_path"] == "Networking/speech/001.md"     # 路径是整理写的
    assert row["speech_checked_complete"] == 0.7 and row["summary"]["tldr"] == "别处刚改的"
    assert disk["custom_topic_labels"] == {"k": "别处"}
    child = _disk(root / "Networking")
    assert child["entries"]["z1xRELMKzrA"]["speech_relative_path"] == "speech/001.md"


def test_整理会议目录_专题文件夹的记录别处改了_加了行_都留下(tmp_path):
    root, data = organizer_fixture(tmp_path)
    organizer.apply(organizer.plan(data, tmp_path), tmp_path / "backup")
    plan = organizer.plan(data, tmp_path)            # 第二次整理：专题文件夹已有记录，不挪文件
    child_dir = root / "Networking"

    def other_child(m):
        m["entries"]["z1xRELMKzrA"]["summary"] = {"tldr": "别处刚改的", "body": ""}
        m["entries"]["added"] = _other_row("added", 9, "transcripts/added.md")
        m["custom_topic_labels"] = {"k": "别处"}

    core_manifest.update(str(child_dir), other_child)
    core_manifest.update(str(root), lambda m: m.update(queued_ids=["别处"]))
    organizer._write_metadata(plan)
    child = _disk(child_dir)
    assert child["entries"]["z1xRELMKzrA"]["summary"]["tldr"] == "别处刚改的"
    assert child["entries"]["z1xRELMKzrA"]["speech_relative_path"] == "speech/001.md"
    assert child["entries"]["added"] == _other_row("added", 9, "transcripts/added.md")
    assert child["custom_topic_labels"] == {"k": "别处"}
    assert child["collection"]["group_title"]                      # 整理写的顶层键还在
    assert _disk(root)["queued_ids"] == ["别处"]


def test_合并整理结果_整理挪走的行去掉_别处加的留下():
    base = {"entries": {"a": {"rank": 1, "entry": {"id": "a"}, "relative_path": "x/a.md"},
                        "gone": {"rank": 2, "entry": {"id": "gone"}}}, "topic_groups": {}}
    disk = json.loads(json.dumps(base))
    disk["entries"]["new"] = {"rank": 3, "entry": {"id": "new"}}
    disk["entries"]["a"]["summary"] = {"tldr": "别处"}
    planned = {"entries": {"a": {"rank": 1, "entry": {"id": "a", "collection": {"c": 1}}, "relative_path": "a.md"}},
               "topic_groups": {"g": ["a"]}}
    merged = organizer.merge_planned(disk, planned, base, organizer.CHILD_OWNED_KEYS)
    assert set(merged["entries"]) == {"a", "new"}
    assert merged["entries"]["a"] == {"rank": 1, "entry": {"id": "a", "collection": {"c": 1}},
                                      "relative_path": "a.md", "summary": {"tldr": "别处"}}
    assert merged["topic_groups"] == {"g": ["a"]}
    assert organizer.merge_planned(disk, planned, None, ()) == planned       # 不知道开头的样子：整份用整理的


# ---------------------------------------------------------------- tracking：已经是锁内读改写的四个，统一走 update

def _feed(tmp_path):
    folder = tmp_path / "信息跟进" / "乙"
    _write(folder, {"entries": {"other": _other_row("other", 1, "other.md"),
                                "b1": _other_row("b1", 2, "b1.md", entry={"id": "b1", "title": "B", "url": "https://y.test/b1"})}})
    return folder


def test_补分类_别处在写_都留下(tmp_path):
    folder = _feed(tmp_path)
    with _other_writer_at_first_access(folder, _hook(folder, same="b1")):
        tracking._backfill_categories({"folder": str(folder)}, [{"id": "b1", "categories": ["AI"]}])
    disk = _assert_hook(folder, same="b1")
    assert disk["entries"]["b1"]["entry"]["categories"] == ["AI"]


def test_补分类_没有处理记录不新建(tmp_path):
    folder = tmp_path / "空"
    os.makedirs(folder)
    tracking._backfill_categories({"folder": str(folder)}, [{"id": "b1", "categories": ["AI"]}])
    assert not os.path.exists(core_manifest.path(str(folder)))


def test_手机存一条信息文章_别处在写_都留下(tmp_path):
    folder = _feed(tmp_path)
    entry = {"id": "n1", "title": "New", "url": "https://y.test/n1", "source_type": "rss", "publish_date": "20261101"}
    with _other_writer_at_first_access(folder, _hook(folder, same="b1")):
        msg = tracking.save_item(str(folder), entry, {"tldr": "t", "body": "b"}, "20261101_New.md", "# New\n")
    disk = _assert_hook(folder, same="b1")
    assert disk["entries"]["n1"]["ok"] is True and disk["entries"]["n1"]["relative_path"] == "20261101_New.md"
    assert disk["entries"]["n1"]["rank"] == 91          # 别处加的那行是 90：编号按磁盘上最新的算
    assert "20261101_New.md" in msg


def test_手机存一条信息文章_已经有了_不写(tmp_path):
    folder = _feed(tmp_path)
    before = open(core_manifest.path(str(folder)), encoding="utf-8").read()
    msg = tracking.save_item(str(folder), {"id": "b1", "title": "B"}, {}, "x.md", "# x\n")
    assert msg.startswith("已经有了") and open(core_manifest.path(str(folder)), encoding="utf-8").read() == before
    assert not os.path.exists(folder / "x.md")


def _episode(eid="e1", title="Ep", day="20261101"):
    return {"id": eid, "title": title, "url": f"https://www.youtube.com/watch?v={eid}", "duration": 600,
            "publish_date": day}


def test_手机存一期节目_别处在写_都留下(tmp_path):
    folder = tmp_path / "Show"
    _write(folder, {"content_type": "series", "entries": {"other": _other_row("other", 1, "transcripts/other.md"),
                                                          "b1": _other_row("b1", 2, "transcripts/b1.md")}})
    with _other_writer_at_first_access(folder, _hook(folder, same="b1")):
        tracking.save_episode(str(folder), _episode(), {"tldr": "t", "body": "- b"}, [(0.0, "Hello.")], "en")
    disk = _assert_hook(folder, same="b1")
    assert disk["entries"]["e1"]["relative_path"] == "transcripts/20261101_Ep.md"
    assert disk["entries"]["e1"]["note_relative_path"].startswith("notes/")


def test_手机存一期节目_补整理稿_同一行别处的改动留下(tmp_path):
    folder = tmp_path / "Show"
    os.makedirs(folder / "transcripts")
    (folder / "transcripts" / "20261101_Ep.md").write_text("# Ep\n")
    row = _other_row("e1", 1, "transcripts/20261101_Ep.md", entry=_episode())
    _write(folder, {"content_type": "series", "entries": {"other": _other_row("other", 2), "e1": row}})
    with _other_writer_at_first_access(folder, _hook(folder, same="e1")):
        msg = tracking.save_episode(str(folder), _episode(), {"tldr": "t", "body": "- b"}, [(0.0, "Hello.")], "en",
                                    speech={"text": "**A**: Hello.", "mode": "original"})
    disk = _assert_hook(folder, same="e1")
    assert msg.startswith("补上了整理稿") and disk["entries"]["e1"]["speech_relative_path"] == "speech/20261101_Ep.md"


def test_手机存一期节目_同一天同名的另一期_不盖掉_文件名加后缀(tmp_path):
    folder = tmp_path / "Show"
    os.makedirs(folder / "transcripts")
    (folder / "transcripts" / "20261101_Ep.md").write_text("# 另一期\n")
    _write(folder, {"content_type": "series",
                    "entries": {"e0": _other_row("e0", 1, "transcripts/20261101_Ep.md", entry=_episode("e0"))}})
    tracking.save_episode(str(folder), _episode("e1"), {"tldr": "t", "body": "- b"}, [(0.0, "Hello.")], "en")
    rows = _disk(folder)["entries"]
    assert rows["e0"]["relative_path"] == "transcripts/20261101_Ep.md"
    assert rows["e1"]["relative_path"] == "transcripts/20261101_Ep_2.md"
    assert (folder / "transcripts" / "20261101_Ep.md").read_text() == "# 另一期\n"


def test_订阅换id挪行_别处在写_都留下(tmp_path):
    folder = tmp_path / "信息跟进" / "乙"
    old = _other_row("old", 2, "old.md", entry={"id": "old", "title": "A post", "url": "https://y.test/p?pos=1",
                                                 "source_type": "rss"})
    _write(folder, {"entries": {"other": _other_row("other", 1, "other.md"), "old": old}})
    entries = [{"id": "new", "title": "A post", "url": "https://y.test/p?pos=1", "source_type": "rss"}]
    with _other_writer_at_first_access(folder, _hook(folder, same="old")):
        moves = tracking._adopt_moved(str(folder), entries)
    assert moves == {"old": "new"}
    disk = _assert_hook(folder, same="new")
    assert "old" not in disk["entries"] and disk["entries"]["new"]["entry"]["id"] == "new"


# ---------------------------------------------------------------- core/feed_ledger 三个、remote_tasks._revive_feed_row

def test_标删除_别处在写_都留下(tmp_path):
    folder = _feed(tmp_path)
    with _other_writer_at_first_access(folder, _hook(folder, same="b1")):
        assert feed_ledger.mark_deleted(str(folder), "b1.md") is True
    row = _assert_hook(folder, same="b1")["entries"]["b1"]
    assert row["deleted"] is True and row["deleted_path"] == "b1.md" and row["relative_path"] is None


def test_放回原处_别处在写_都留下(tmp_path):
    folder = _feed(tmp_path)
    feed_ledger.mark_deleted(str(folder), "b1.md")
    # 删掉了的行别的写入方改不动（存的时候删除标记以磁盘为准），这里不插同一行的改动
    with _other_writer_at_first_access(folder, _hook(folder)):
        assert feed_ledger.revive(str(folder), "b1.md") is True
    row = _assert_hook(folder)["entries"]["b1"]
    assert row["ok"] is True and "deleted" not in row and row["relative_path"] == "b1.md"


def test_改标题摘要_别处在写_都留下(tmp_path):
    folder = _feed(tmp_path)
    with _other_writer_at_first_access(folder, _hook(folder, same="b1")):
        assert feed_ledger.patch_cache(str(folder), "b1.md", title="新标题", summary={"tldr": "新"}) is True
    row = _assert_hook(folder, same="b1")["entries"]["b1"]
    assert row["entry"]["title"] == "新标题" and row["summary"]["tldr"] == "新"


@pytest.mark.parametrize("fn", ["mark_deleted", "revive", "patch_cache"])
def test_信息文章行_没有处理记录不新建(tmp_path, fn):
    folder = tmp_path / "空"
    os.makedirs(folder)
    assert getattr(feed_ledger, fn)(str(folder), "x.md") is False
    assert not os.path.exists(core_manifest.path(str(folder)))


def test_手机新建文章放回_别处在写_都留下(tmp_path):
    folder = _feed(tmp_path)
    feed_ledger.mark_deleted(str(folder), "b1.md")
    with _other_writer_at_first_access(folder, _hook(folder)):   # 同上，不插同一行的改动
        assert remote_tasks._revive_feed_row(str(folder / "b1 改名.md"), {"restored_from": "b1.md"}) == ""
    row = _assert_hook(folder)["entries"]["b1"]
    assert row["ok"] is True and row["relative_path"] == "b1 改名.md"


def test_手机新建文章放回_没有处理记录不新建(tmp_path):
    folder = tmp_path / "空"
    os.makedirs(folder)
    assert "没有处理记录" in remote_tasks._revive_feed_row(str(folder / "x.md"), {})
    assert not os.path.exists(core_manifest.path(str(folder)))
