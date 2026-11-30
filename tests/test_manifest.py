"""处理记录模块 core/manifest.py：读（文件不在、读不出来、格式不对）、写（原子写、手动填的会议时间以磁盘为准）、
锁（同一线程可嵌套）、旧名字转出（summit_dates 里的老名字就是新模块里的同一个函数）、检查（每一种提示各一条）、建行（字段顺序、没传的项不写、下一条的编号）。"""

import json
import os
import re
import threading

import pytest

from core import manifest, summit_dates


def _write(folder, data):
    os.makedirs(folder, exist_ok=True)
    with open(manifest.path(str(folder)), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def _row(vid="a", **kw):
    row = {"rank": 1, "entry": {"id": vid, "title": "t", "publish_date": "20261101"}, "ok": True,
           "relative_path": "transcripts/a.md", "summary": None}
    row.update(kw)
    return row


# ---------------------------------------------------------------- 读

def test_load_文件不在返回空记录(tmp_path):
    assert manifest.load(str(tmp_path)) == {"entries": {}}


def test_load_读出原样内容(tmp_path):
    data = {"entries": {"a": _row()}, "content_type": "series"}
    _write(tmp_path, data)
    assert manifest.load(str(tmp_path)) == data


def test_load_JSON坏了抛ManifestCorrupt并带文件路径(tmp_path):
    with open(manifest.path(str(tmp_path)), "w", encoding="utf-8") as f:
        f.write("{坏的")
    with pytest.raises(manifest.ManifestCorrupt) as e:
        manifest.load(str(tmp_path))
    assert manifest.path(str(tmp_path)) in str(e.value)
    assert "读不出来" in str(e.value)


@pytest.mark.parametrize("bad", [[1, 2], {"entries": []}, {"other": 1}])
def test_load_形状不对抛ManifestCorrupt并带文件路径(tmp_path, bad):
    _write(tmp_path, bad)
    with pytest.raises(manifest.ManifestCorrupt) as e:
        manifest.load(str(tmp_path))
    assert manifest.path(str(tmp_path)) in str(e.value)
    assert "格式不对" in str(e.value)


# ---------------------------------------------------------------- 写

def test_save_缩进2且保留中文且原子写(tmp_path, monkeypatch):
    calls = []
    from core import atomic
    real = atomic.write_json

    def spy(path, data, **kw):
        calls.append((path, kw))
        return real(path, data, **kw)

    monkeypatch.setattr(atomic, "write_json", spy)
    folder = tmp_path / "f"
    folder.mkdir()
    manifest.save(str(folder), {"entries": {"a": _row()}, "host_name": "张三"})
    assert calls == [(manifest.path(str(folder)), {"indent": 2})]
    text = open(manifest.path(str(folder)), encoding="utf-8").read()
    assert "张三" in text and "\\u" not in text
    assert text.startswith('{\n  "entries"')
    assert os.listdir(folder) == [".manifest.json"]


def test_save_磁盘上手动填的会议时间盖过内存里的(tmp_path):
    disk = {"start": "2026-10-13", "end": "2026-10-15", "source": "manual"}
    _write(tmp_path, {"entries": {}, "event_dates": disk})
    mem = {"entries": {}, "event_dates": {"start": "2026-01-01", "end": "2026-01-02", "source": "agenda"}}
    manifest.save(str(tmp_path), mem)
    assert mem["event_dates"] == disk
    assert manifest.load(str(tmp_path))["event_dates"] == disk


def test_save_内存里是手动填的但磁盘上没有就丢掉(tmp_path):
    _write(tmp_path, {"entries": {}})
    mem = {"entries": {}, "event_dates": {"start": "2026-10-13", "end": "2026-10-15", "source": "manual"}}
    manifest.save(str(tmp_path), mem)
    assert "event_dates" not in mem
    assert "event_dates" not in manifest.load(str(tmp_path))


def test_save_磁盘上读不出来时按内存写(tmp_path):
    with open(manifest.path(str(tmp_path)), "w", encoding="utf-8") as f:
        f.write("{坏的 event_dates")
    mem = {"entries": {}, "event_dates": {"start": "2026-10-13", "end": "2026-10-15", "source": "manual"}}
    manifest.save(str(tmp_path), mem)
    assert manifest.load(str(tmp_path)) == mem


def _deleted(vid="a", name="a.md"):
    return _row(vid, ok=False, no_content=True, deleted=True, deleted_path=name, relative_path=None,
                error="删掉了")


def test_save_磁盘上删掉的行盖过内存里旧副本的那行(tmp_path):
    _write(tmp_path, {"entries": {"a": _deleted(), "b": _row("b")}})
    mem = {"entries": {"a": _row("a", relative_path="a.md"), "b": _row("b", error="任务改的"), "c": _row("c")}}
    manifest.save(str(tmp_path), mem)
    rows = manifest.load(str(tmp_path))["entries"]
    assert rows["a"] == _deleted() and rows["b"]["error"] == "任务改的" and "c" in rows
    assert mem["entries"]["a"] == _deleted(), "内存里那份也跟上"


def test_save_内存里删掉的行磁盘上已经恢复就用磁盘的(tmp_path):
    _write(tmp_path, {"entries": {"a": _row("a", relative_path="a.md")}})
    manifest.save(str(tmp_path), {"entries": {"a": _deleted()}})
    assert manifest.load(str(tmp_path))["entries"]["a"]["ok"] is True


def test_save_删掉的行在内存里挪到了新id_不留旧id(tmp_path):
    _write(tmp_path, {"entries": {"a": _deleted()}})
    moved = _row("a2", relative_path="a.md")
    moved["entry"]["url"] = "https://x.test/new"
    manifest.save(str(tmp_path), {"entries": {"a2": moved}})
    rows = manifest.load(str(tmp_path))["entries"]
    assert list(rows) == ["a2"] and rows["a2"]["deleted"] is True
    assert rows["a2"]["entry"]["id"] == "a2" and rows["a2"]["entry"]["url"] == "https://x.test/new"


def test_save_ledger自己写删除标记时不接磁盘上的(tmp_path):
    _write(tmp_path, {"entries": {"a": _row("a", relative_path="a.md")}})
    manifest.save(str(tmp_path), {"entries": {"a": _deleted()}}, ledger=True)
    assert manifest.load(str(tmp_path))["entries"]["a"]["deleted"] is True


def test_save_没有删除标记时不改内存里的(tmp_path):
    _write(tmp_path, {"entries": {"a": _row("a")}})
    mem = {"entries": {"a": _row("a", error="新的")}}
    manifest.save(str(tmp_path), mem)
    assert manifest.load(str(tmp_path))["entries"]["a"]["error"] == "新的"


# ---------------------------------------------------------------- 锁

def test_manifest_lock_同一线程可以嵌套(tmp_path):
    done = []

    def run():
        with manifest.manifest_lock(str(tmp_path)):
            with manifest.manifest_lock(str(tmp_path)):
                with manifest.manifest_lock(str(tmp_path / ".")):
                    done.append(1)

    t = threading.Thread(target=run)
    t.start()
    t.join(5)
    assert not t.is_alive()
    assert done == [1]


def test_manifest_lock_另一个线程要等拿着的线程放开(tmp_path):
    order = []
    inside = threading.Event()
    release = threading.Event()

    def first():
        with manifest.manifest_lock(str(tmp_path)):
            inside.set()
            release.wait(5)
            order.append("first")

    def second():
        inside.wait(5)
        with manifest.manifest_lock(str(tmp_path)):
            order.append("second")

    ts = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in ts:
        t.start()
    inside.wait(5)
    release.set()
    for t in ts:
        t.join(5)
    assert order == ["first", "second"]


def test_manifest_lock_锁文件放在设置目录下不放在笔记库里(tmp_path):
    folder = tmp_path / "notes_dir"
    folder.mkdir()
    with manifest.manifest_lock(str(folder)):
        pass
    assert os.listdir(folder) == []
    assert os.path.dirname(manifest.lock_dir()) == os.path.dirname(os.environ["SPARK_SETTINGS_FILE"])


# ---------------------------------------------------------------- 旧名字转出

def test_summit_dates里的老名字就是新模块里的同一个函数():
    assert summit_dates.save_manifest is manifest.save
    assert summit_dates.manifest_lock is manifest.manifest_lock
    assert summit_dates.manifest_path is manifest.path
    assert summit_dates.lock_dir is manifest.lock_dir
    assert summit_dates.lock_key is manifest.lock_key
    assert summit_dates.adopt_disk_event_dates is manifest.adopt_disk_event_dates


def test_pipeline里的老名字转到新模块(tmp_path):
    from apps.summit2md import pipeline
    assert pipeline.ManifestCorrupt is manifest.ManifestCorrupt
    assert pipeline._manifest_path(str(tmp_path)) == manifest.path(str(tmp_path))
    pipeline._save_manifest(str(tmp_path), {"entries": {}})
    assert manifest.load(str(tmp_path)) == pipeline._load_manifest(str(tmp_path)) == {"entries": {}}


# ---------------------------------------------------------------- 检查

def test_problems_干净的记录没有问题():
    data = {"entries": {"a": _row(), "b": _row("b", ok=False, relative_path=None, error="x")},
            "content_type": "series"}
    assert manifest.problems(data) == []


def test_problems_删掉的信息文章那行合定义(tmp_path):
    assert manifest.problems({"entries": {"a": _deleted()}}, folder=str(tmp_path)) == []


def test_problems_整份不是对象():
    assert manifest.problems([]) == ["整份记录不是对象，是 list"]


def test_problems_顶层多出定义里没有的字段():
    assert manifest.problems({"entries": {}, "zzz": 1}) == ["顶层有定义里没有的字段：zzz"]


def test_problems_entries不是对象():
    assert manifest.problems({"entries": []}) == ["entries 不是对象，是 list"]


def test_problems_行不是对象():
    assert manifest.problems({"entries": {"a": 5}}) == ["条目 a：这一行不是对象，是 int"]


def test_problems_行里多出字段():
    out = manifest.problems({"entries": {"a": _row(zzz=1)}})
    assert out == ["条目 a：行里有定义里没有的字段：zzz"]


def test_problems_entry不是对象():
    row = _row()
    row["entry"] = "x"
    assert manifest.problems({"entries": {"a": row}}) == ["条目 a：entry 不是对象，是 str"]


def test_problems_entry里多出字段():
    row = _row()
    row["entry"]["zzz"] = 1
    assert manifest.problems({"entries": {"a": row}}) == ["条目 a：entry 里有定义里没有的字段：zzz"]


def test_problems_entry_id跟键对不上():
    out = manifest.problems({"entries": {"b": _row("a")}})
    assert out == ["条目 b：entry.id 是 'a'，跟键对不上"]


@pytest.mark.parametrize("day", ["2026-11-01", "2026110", 20261101, ""])
def test_problems_publish_date不是YYYYMMDD(day):
    row = _row()
    row["entry"]["publish_date"] = day
    out = manifest.problems({"entries": {"a": row}})
    assert out == [f"条目 a：publish_date 不是 YYYYMMDD：{day!r}"]


def test_problems_publish_date可以是空值():
    row = _row()
    row["entry"]["publish_date"] = None
    assert manifest.problems({"entries": {"a": row}}) == []


def test_problems_ok不是真假值():
    out = manifest.problems({"entries": {"a": _row(ok="yes")}})
    assert out == ["条目 a：ok 不是真假值：'yes'"]


@pytest.mark.parametrize("rank", [None, "1", 1.5, True])
def test_problems_rank不是整数(rank):
    out = manifest.problems({"entries": {"a": _row(rank=rank)}})
    assert out == [f"条目 a：rank 不是整数：{rank!r}"]


def test_problems_summary不是对象():
    out = manifest.problems({"entries": {"a": _row(summary="x")}})
    assert out == ["条目 a：summary 不是对象，是 str"]


@pytest.mark.parametrize("rel", ["/abs/a.md", "../a.md", "x/../a.md", "", 5])
def test_problems_路径不是相对路径(rel):
    out = manifest.problems({"entries": {"a": _row(relative_path=rel, speech_relative_path="speech/a.md")}})
    assert out == [f"条目 a：relative_path 不是文件夹里的相对路径：{rel!r}"]


def test_problems_ok是真但一个文件都没记():
    out = manifest.problems({"entries": {"a": _row(relative_path=None)}})
    assert out == ["条目 a：ok 是真，但一个文件都没记"]


def test_problems_给了文件夹就看文件在不在(tmp_path):
    data = {"entries": {"a": _row(speech_relative_path="speech/a.md")}}
    os.makedirs(tmp_path / "transcripts")
    (tmp_path / "transcripts" / "a.md").write_text("x", encoding="utf-8")
    assert manifest.problems(data, str(tmp_path)) == ["条目 a：speech_relative_path 写着的文件不在：speech/a.md"]
    os.makedirs(tmp_path / "speech")
    (tmp_path / "speech" / "a.md").write_text("x", encoding="utf-8")
    assert manifest.problems(data, str(tmp_path)) == []


def test_problems_没给文件夹不看文件在不在():
    assert manifest.problems({"entries": {"a": _row()}}) == []


def test_problems_没成的行不查文件(tmp_path):
    data = {"entries": {"a": _row(ok=False, relative_path="transcripts/gone.md")}}
    assert manifest.problems(data, str(tmp_path)) == []


def test_problems_真实笔记库里见到的三个字段不报定义里没有():
    row = _row(speech_checked_complete=0.55)
    row["entry"].update(agenda_title="开幕", want_summary=False)
    assert manifest.problems({"entries": {"a": row}}) == []


# ---------------------------------------------------------------- 建行

def test_next_rank_没有行时是1():
    assert manifest.next_rank([]) == 1


def test_next_rank_最大编号加一_没有rank的行当0():
    assert manifest.next_rank([{"rank": 3}, {"rank": 7}, {}]) == 8
    assert manifest.next_rank([{}]) == 1


def test_next_rank_reserved里的编号也算():
    assert manifest.next_rank([{"rank": 2}], [5, 4]) == 6
    assert manifest.next_rank([{"rank": 9}], [5]) == 10
    assert manifest.next_rank([], [3]) == 4


def test_next_rank_rank是None照原样报错():
    with pytest.raises(TypeError):
        manifest.next_rank([{"rank": None}, {"rank": 1}])


def test_new_row_字段顺序固定_extra接在最后(monkeypatch):
    monkeypatch.setattr(manifest.time, "strftime", lambda fmt: "2026-11-30T10:00:00")
    row = manifest.new_row(no_content=True, truncated=False, summary=None, speech_lang_mode="separate",
                           speech_en_relative_path="speech/a_EN.md", speech_relative_path="speech/a.md",
                           relative_path="transcripts/a.md", error=None, ok=True, entry={"id": "a"}, rank=2,
                           blocked_count=1)
    assert list(row) == ["rank", "entry", "ok", "error", "relative_path", "speech_relative_path",
                         "speech_en_relative_path", "speech_lang_mode", "summary", "truncated", "updated_at",
                         "no_content", "blocked_count"]
    assert row["updated_at"] == "2026-11-30T10:00:00"
    assert row["no_content"] is True and row["blocked_count"] == 1


def test_new_row_updated_at的格式():
    row = manifest.new_row(rank=1, entry={"id": "a"}, ok=True)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", row["updated_at"])


def test_new_row_没传的项不写_传None写成null():
    row = manifest.new_row(rank=None, entry={"id": "a"}, ok=False, error=None, summary=None)
    assert list(row) == ["rank", "entry", "ok", "error", "summary", "updated_at"]
    assert row["rank"] is None and row["error"] is None and row["summary"] is None
    assert repr(manifest.ABSENT) == "ABSENT"


def test_new_row_entry原样放进去不拷贝():
    entry = {"id": "a", "随便什么": 1}
    row = manifest.new_row(rank=1, entry=entry, ok=True)
    assert row["entry"] is entry
