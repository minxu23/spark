"""B6（docs/电脑端演进方案.md 决定 3）的验收：流水线、信息跟进跑到一半时，别的写入方改了处理记录，改动不被冲掉。

「别的写入方」在任务的模型调用（或下载字幕）那一刻插进去写磁盘：打桩的函数里直接调 core.manifest.update，
不用线程、不靠 sleep，每次都在同一个位置插入。
编号：
1. 任务运行期间别处改了另一行；
2. 别处改了同一行的另一个字段（同一个字段：后写的算数）；
3. 别处加了一行；
4. 两个写入方同时加行，编号和文件名不相撞；
5. 换 id 挪行时别处在写：第 3 小批做，这里没有；
6. 删除标记和手填会议时间的保护仍然有效。
"""

import json
import os
from unittest import mock

import pytest

from apps.summit2md import pipeline, tracking
from core import manifest as core_manifest
from core import sources

URL = "https://www.youtube.com/playlist?list=test"
LLM = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}
MANUAL = {"start": "2026-10-13", "end": "2026-10-15", "source": "manual"}


def _disk(folder) -> dict:
    return core_manifest.load(str(folder))


def _write(folder, data) -> None:
    os.makedirs(str(folder), exist_ok=True)
    with open(core_manifest.path(str(folder)), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _other_row(vid, rank, rel=None, **kw):
    row = {"rank": rank, "entry": {"id": vid, "title": vid, "url": f"https://o.test/{vid}", "duration": 0}, "ok": True,
           "relative_path": rel or f"transcripts/{vid}.md", "summary": {"tldr": "别人的", "body": ""}}
    row.update(kw)
    return row


def _entry(vid="s1", title="A talk", **kw):
    e = {"id": vid, "title": title, "url": f"https://www.youtube.com/watch?v={vid}", "duration": 60}
    e.update(kw)
    return e


def _run(tmp_path, entries, *, hook, title="Conf", content_type="summit", do_summary=True,
         subtitle=True, **kw):
    """跑一次流水线。hook() 在模型调用那一刻（do_summary）或下载字幕那一刻（subtitle=False，返回没有字幕）执行。"""
    vtt = tmp_path / "source.vtt"
    vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nEnglish text.\n")

    def fake_summarize(*a, **k):
        hook()
        return "TLDR: ok\n- point"

    def fake_download(*a, **k):
        if not subtitle:
            hook()
            return None
        return {"path": str(vtt), "lang": "en", "description": "", "kind": "auto"}

    with mock.patch.object(pipeline, "download_subtitle", side_effect=fake_download), \
         mock.patch.object(pipeline, "summarize", side_effect=fake_summarize):
        return pipeline.process_job(summit_title=title, source_url=URL, entries=entries,
                                    output_base_dir=str(tmp_path), backend="api", api_key="", model="m",
                                    lang_prefs=["en"], do_summary=do_summary, do_overall_summary=False,
                                    content_type=content_type, **kw)


# ---------------------------------------------------------------- 流水线写完一条（finalize_row）

@pytest.mark.parametrize("ok", [True, False], ids=["做成", "没做成"])
def test_1_3_任务运行期间别处改了另一行_加了一行_都留下(tmp_path, ok):
    out = tmp_path / "Conf"
    _write(out, {"entries": {"old": _other_row("old", 1)}})

    def other_writer():
        def fn(m):
            m["entries"]["old"]["summary"] = {"tldr": "别处刚改的", "body": ""}
            m["entries"]["x"] = _other_row("x", 7)
        core_manifest.update(str(out), fn)

    _run(tmp_path, [_entry()], hook=other_writer, subtitle=ok, do_summary=ok)
    rows = _disk(out)["entries"]
    assert rows["old"]["summary"] == {"tldr": "别处刚改的", "body": ""}      # 1
    assert rows["x"] == _other_row("x", 7)                                     # 3
    assert rows["s1"]["ok"] is ok


def test_2_同一行别的字段留下_同一个字段后写的算数(tmp_path):
    out = tmp_path / "Conf"
    old = {"rank": 4, "entry": _entry("n1", "Again"), "ok": False, "error": "上次失败", "relative_path": None,
           "speech_relative_path": None, "summary": None}
    _write(out, {"content_type": "summit", "entries": {"n1": old}})

    def other_writer():
        def fn(m):
            row = m["entries"]["n1"]
            row["speech_checked_complete"] = 0.9            # 流水线不管的字段
            row["note_relative_path"] = "notes/别处写的.md"
            row["error"] = "别处写的错误"                    # 流水线也写的字段：流水线后写
            row["entry"]["categories"] = ["别处"]            # entry 里流水线不管的字段
        core_manifest.update(str(out), fn)

    _run(tmp_path, [_entry("n1", "Again")], hook=other_writer, subtitle=False, do_summary=False)
    row = _disk(out)["entries"]["n1"]
    assert row["speech_checked_complete"] == 0.9
    assert row["note_relative_path"] == "notes/别处写的.md"
    assert row["entry"]["categories"] == ["别处"]
    assert row["error"].startswith("未能下载到字幕")      # 同一个字段：后写的（流水线）算数
    # 之后别处再写同一个字段，又是它算数
    core_manifest.update(str(out), lambda m: m["entries"]["n1"].update(error="更晚写的"))
    assert _disk(out)["entries"]["n1"]["error"] == "更晚写的"


def test_4_两个写入方同时加行_编号和文件名不撞(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {"a": _other_row("a", 1, "transcripts/001_a.md")}})

    def other_writer():
        # 任务手里算好的下一个编号是 2、文件名会是 002_A talk：别处抢先加了一行，正好占了这两个
        core_manifest.update(str(out), lambda m: m["entries"].__setitem__(
            "x", _other_row("x", 2, "transcripts/002_A talk.md")))

    _run(tmp_path, [_entry()], hook=other_writer)
    rows = _disk(out)["entries"]
    assert rows["x"]["rank"] == 2 and rows["x"]["relative_path"] == "transcripts/002_A talk.md"
    assert rows["s1"]["rank"] == 3 and rows["s1"]["relative_path"] == "transcripts/003_A talk.md"
    assert os.path.isfile(out / "transcripts" / "003_A talk.md")


def test_4_节目按日期起名_同名时加后缀(tmp_path):
    out = tmp_path / "Show"
    _write(out, {"content_type": "series", "entries": {}})

    def other_writer():
        core_manifest.update(str(out), lambda m: m["entries"].__setitem__(
            "x", _other_row("x", 1, "transcripts/20261101_A talk.md")))

    _run(tmp_path, [_entry(publish_date="20261101")], hook=other_writer, title="Show", content_type="series")
    rows = _disk(out)["entries"]
    assert rows["x"]["rank"] == 1
    assert rows["s1"]["rank"] == 2 and rows["s1"]["relative_path"] == "transcripts/20261101_A talk_2.md"


def test_4_没走到起名就失败的新行_编号也不撞(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {}})
    hook = lambda: core_manifest.update(str(out), lambda m: m["entries"].__setitem__("x", _other_row("x", 1)))
    _run(tmp_path, [_entry("f1", "Bad")], hook=hook, subtitle=False, do_summary=False)
    rows = _disk(out)["entries"]
    assert rows["x"]["rank"] == 1 and rows["f1"]["rank"] == 2 and rows["f1"]["ok"] is False


def test_6_删除标记和手填会议时间仍以磁盘为准(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {"d": _other_row("d", 1, "d.md")}})

    def other_writer():
        def fn(m):
            m["entries"]["d"].update(ok=False, no_content=True, deleted=True, deleted_path="d.md",
                                     relative_path=None)
        core_manifest.update(str(out), fn, ledger=True)
        from core import summit_dates
        summit_dates.set_manual(str(out), MANUAL["start"], MANUAL["end"])

    _run(tmp_path, [_entry(agenda_meta={"day": "2026-01-05", "time": "9:00"})], hook=other_writer)
    disk = _disk(out)
    assert disk["event_dates"] == MANUAL
    assert disk["entries"]["d"]["deleted"] is True and disk["entries"]["d"]["ok"] is False


def test_跳过的条目只改自己那一行的几项(tmp_path):
    out = tmp_path / "Conf"
    os.makedirs(out / "transcripts")
    (out / "transcripts" / "001_Talk.md").write_text("# Talk\n")
    row = {"rank": 1, "entry": _entry("k1", "Talk"), "ok": True, "relative_path": "transcripts/001_Talk.md",
           "summary": {"tldr": "t", "body": "b"}}
    _write(out, {"entries": {"k1": row}})
    real_plan = pipeline._entry_plan
    calls = []

    def plan(*a, **k):
        calls.append(1)
        if len(calls) == 2:   # 第 1 次是开头的概览，第 2 次是逐条处理到这一条：这时别处加了一行
            core_manifest.update(str(out), lambda m: m["entries"].__setitem__("x", _other_row("x", 2)))
        return real_plan(*a, **k)

    with mock.patch.object(pipeline, "_entry_plan", side_effect=plan):
        pipeline.process_job(summit_title="Conf", source_url=URL,
                             entries=[_entry("k1", "Talk", session_type_override="keynote")],
                             output_base_dir=str(tmp_path), backend="api", api_key="", model="m",
                             lang_prefs=["en"], do_summary=False, do_overall_summary=False)
    rows = _disk(out)["entries"]
    assert "x" in rows and rows["k1"]["entry"]["session_type_override"] == "keynote"


def test_停下时放掉占的编号和文件名(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {}})
    with mock.patch.object(pipeline, "_write_keeping_highlights", side_effect=pipeline.Stopped()):
        res = _run(tmp_path, [_entry()], hook=lambda: None)
    assert res["stopped"] is True
    assert _disk(out)["entries"] == {}


def test_任务完成后内存里的副本是最新的(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {}})
    hook = lambda: core_manifest.update(str(out), lambda m: m["entries"].__setitem__("x", _other_row("x", 5)))
    res = _run(tmp_path, [_entry()], hook=hook)
    assert {r["entry"]["id"] for r in res["full_rows"]} == {"s1", "x"}     # 总览页按最新的行出


# ---------------------------------------------------------------- 第 2 小批：任务开头的顶层键、刷新总结、单集笔记写回

def test_任务开头的顶层键_不冲掉任务读记录以后别处加的行(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {}, "host_name": "旧主持人"})
    stale = pipeline._load_manifest(str(out))       # 任务开头读的
    core_manifest.update(str(out), lambda m: (m["entries"].__setitem__("x", _other_row("x", 1)),
                                               m.update(custom_topic_labels={"k": "别处"})))
    with mock.patch.object(pipeline, "_load_manifest", return_value=stale):
        _run(tmp_path, [], hook=lambda: None, collection=None, host_name="")
    disk = _disk(out)
    assert "x" in disk["entries"] and disk["custom_topic_labels"] == {"k": "别处"}
    assert (disk["content_type"], disk["source_url"], disk["host_name"]) == ("summit", URL, "旧主持人")


def _summary_run(tmp_path, hook, *, stop=False):
    """两条议题都做成，再生成大会总结；hook 在大会总结的模型调用那一刻执行。"""
    out = tmp_path / "Conf"
    _write(out, {"entries": {"old": _other_row("old", 1)}})

    def per_call(*a, **k):
        if k.get("max_tokens") == 20000:          # 大会总结那一次
            hook()
            if stop:
                raise pipeline.Stopped()
            return "### 要点\n- 总结正文"
        return "TLDR: ok\n- point"

    vtt = tmp_path / "source.vtt"
    vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nEnglish text.\n")
    with mock.patch.object(pipeline, "download_subtitle",
                           return_value={"path": str(vtt), "lang": "en", "description": "", "kind": "auto"}), \
         mock.patch.object(pipeline, "summarize", side_effect=per_call):
        res = pipeline.process_job(summit_title="Conf", source_url=URL, entries=[_entry("s1"), _entry("s2", "B")],
                                   output_base_dir=str(tmp_path), backend="api", api_key="", model="m",
                                   lang_prefs=["en"], do_summary=True)
    return out, res


def test_刷新总结_模型调用期间别处的修改留下_总结只写自己的键(tmp_path):
    def other_writer():
        out = tmp_path / "Conf"

        def fn(m):
            m["entries"]["old"]["summary"] = {"tldr": "别处刚改的", "body": ""}       # 1：另一行
            m["entries"]["s1"]["speech_checked_complete"] = 0.7                      # 2：同一行别的字段
            m["entries"]["x"] = _other_row("x", 9)                                   # 3：加了一行
            m["custom_topic_labels"] = {"k": "别处"}                                 # 别的顶层键
            m["overall_summary"] = "别处写的总结"                                     # 同一个键：任务后写
        core_manifest.update(str(out), fn)
        from core import summit_dates
        summit_dates.set_manual(str(out), MANUAL["start"], MANUAL["end"])           # 6

    out, res = _summary_run(tmp_path, other_writer)
    disk = _disk(out)
    assert disk["entries"]["old"]["summary"]["tldr"] == "别处刚改的"
    assert disk["entries"]["s1"]["speech_checked_complete"] == 0.7
    assert disk["entries"]["x"] == _other_row("x", 9)
    assert disk["custom_topic_labels"] == {"k": "别处"}
    assert disk["event_dates"] == MANUAL
    assert "总结正文" in disk["overall_summary"]                                    # 后写的算数
    assert "x" in {r["entry"]["id"] for r in res["full_rows"]}                      # 总览页按最新的行出
    with open(res["index_path"], encoding="utf-8") as f:
        assert "总结正文" in f.read()


def test_刷新总结_停下时不写总结_别处写的留下(tmp_path):
    def other_writer():
        core_manifest.update(str(tmp_path / "Conf"), lambda m: m.update(overall_summary="别处写的总结"))

    out, res = _summary_run(tmp_path, other_writer, stop=True)
    assert res["stopped"] is True
    assert _disk(out)["overall_summary"] == "别处写的总结"


def test_单集笔记写回_只写笔记路径_别处的修改留下(tmp_path):
    out = tmp_path / "Show"
    _write(out, {"content_type": "series", "entries": {"old": _other_row("old", 1)}})
    real = pipeline.render_episode_note

    def render(*a, **k):
        # 写笔记的时候别处改了另一行、加了一行
        core_manifest.update(str(out), lambda m: (m["entries"]["old"].update(summary={"tldr": "别处"}),
                                                   m["entries"].__setitem__("x", _other_row("x", 9))))
        return real(*a, **k)

    with mock.patch.object(pipeline, "render_episode_note", side_effect=render):
        _run(tmp_path, [_entry(publish_date="20261101")], hook=lambda: None, title="Show", content_type="series")
    rows = _disk(out)["entries"]
    assert rows["old"]["summary"] == {"tldr": "别处"} and "x" in rows
    assert rows["s1"]["note_relative_path"].startswith("notes/")


# ---------------------------------------------------------------- 信息跟进处理一条（tracking.process_item 的 record）

def _sub(tmp_path):
    return {"id": "s", "name": "乙", "folder": str(tmp_path / "信息跟进" / "乙"), "source_type": "rss",
            "category": "c"}


def _item(eid="b1", title="Post one"):
    return {"id": eid, "title": title, "url": f"https://y.test/{eid}", "source_type": "rss",
            "publish_date": "20261104"}


def _process(sub, item, hook, *, blocked=False):
    def fake_summarize(*a, **k):
        hook()
        return "TLDR: 一句\n- 点"

    def fake_fetch(*a, **k):
        if blocked:
            hook()
            raise sources.FetchBlocked("被拦了")
        return {"markdown": "第一段正文。" * 20 + "\n\n" + "第二段正文。" * 20, "images": {}}

    with mock.patch.object(tracking, "_fetch_article", side_effect=fake_fetch), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=fake_summarize):
        return tracking.process_item(sub, item, llm=LLM, summary_length="medium", max_chars=20000)


def test_信息跟进_1_2_3_成功分支_别的行和同一行别的字段都留下(tmp_path):
    sub = _sub(tmp_path)
    folder = sub["folder"]
    _write(folder, {"entries": {"old": _other_row("old", 1, "old.md"),
                                "b1": {"rank": 2, "entry": _item(), "ok": False, "error": "上次失败",
                                       "relative_path": None, "summary": None}}})

    def other_writer():
        def fn(m):
            m["entries"]["old"]["summary"] = {"tldr": "别处刚改的", "body": ""}
            m["entries"]["new"] = _other_row("new", 3, "new.md")
            m["entries"]["b1"]["entry"]["categories"] = ["别处补的分类"]
            m["entries"]["b1"]["speech_checked_complete"] = 0.5
            m["entries"]["b1"]["error"] = "别处写的"
        core_manifest.update(folder, fn)

    assert _process(sub, _item(), other_writer)["ok"]
    rows = _disk(folder)["entries"]
    assert rows["old"]["summary"]["tldr"] == "别处刚改的"
    assert rows["new"] == _other_row("new", 3, "new.md")
    assert rows["b1"]["entry"]["categories"] == ["别处补的分类"]
    assert rows["b1"]["speech_checked_complete"] == 0.5
    assert rows["b1"]["ok"] is True and rows["b1"]["error"] is None    # 同一个字段：后写的算数


def test_信息跟进_失败分支_别处加的行留下(tmp_path):
    sub = _sub(tmp_path)
    folder = sub["folder"]
    _write(folder, {"entries": {}})
    hook = lambda: core_manifest.update(folder, lambda m: m["entries"].__setitem__("x", _other_row("x", 1, "x.md")))
    assert not _process(sub, _item(), hook, blocked=True)["ok"]
    rows = _disk(folder)["entries"]
    assert rows["x"]["rank"] == 1 and rows["b1"]["rank"] == 2 and rows["b1"]["blocked_count"] == 1


def test_信息跟进_失败分支_以前成功过的只记last_error_别处的改动留下(tmp_path):
    sub = _sub(tmp_path)
    folder = sub["folder"]
    _write(folder, {"entries": {"b1": _other_row("b1", 1, "b1.md")}})
    hook = lambda: core_manifest.update(folder, lambda m: m["entries"]["b1"].update(summary={"tldr": "别处"}))
    _process(sub, _item(), hook, blocked=True)
    row = _disk(folder)["entries"]["b1"]
    assert row["ok"] is True and row["last_error"] == "被拦了" and row["summary"] == {"tldr": "别处"}


def test_信息跟进_4_同时加行_编号和文件名不撞(tmp_path):
    sub = _sub(tmp_path)
    folder = sub["folder"]
    _write(folder, {"entries": {}})
    taken = {}

    def other_writer():
        # 别处抢先加了一行：编号 1，文件名正好是这一条要用的名字
        name = "20261104_Post one.md"
        taken["name"] = name

        # 别处只记了行、文件还没写（比如占位行）：光看文件在不在认不出来
        core_manifest.update(folder, lambda m: m["entries"].__setitem__("x", _other_row("x", 1, name)))

    got = _process(sub, _item(), other_writer)
    rows = _disk(folder)["entries"]
    assert rows["x"]["rank"] == 1 and rows["b1"]["rank"] == 2
    assert rows["b1"]["relative_path"] != taken["name"] == rows["x"]["relative_path"]
    assert got["relative_path"] == rows["b1"]["relative_path"]


def test_信息跟进_6_处理时被删掉的不写回(tmp_path):
    sub = _sub(tmp_path)
    folder = sub["folder"]
    _write(folder, {"entries": {"b1": {"rank": 1, "entry": _item(), "ok": False, "error": "上次失败",
                                       "relative_path": None, "summary": None}}})

    def other_writer():
        # 阅读页删除（core/feed_ledger.mark_deleted 写的样子）
        core_manifest.update(folder, lambda m: m["entries"]["b1"].update(
            ok=False, no_content=True, deleted=True, deleted_path="b1.md", error=feed_ledger.DELETED_NOTE),
            ledger=True)

    from core import feed_ledger
    got = _process(sub, _item(), other_writer)
    assert got["ok"] is False and got["error"] == feed_ledger.DELETED_NOTE
    row = _disk(folder)["entries"]["b1"]
    assert row["deleted"] is True and row["ok"] is False
    assert [n for n in os.listdir(folder) if n.endswith(".md")] == []


@pytest.mark.parametrize("pending", ["5_换id挪行时别处在写"])
def test_5_换id挪行_第3小批再做(pending):
    pytest.skip("第 3 小批（改行 id、rank、路径的维护动作）再做")


# ---------------------------------------------------------------- 审查后补：旧占位行、放不掉的占位、只看本任务处理的行

def _leftover(rank=5):
    """上一版占位行的样子（entry 只有 id）：任务崩了没放掉。"""
    return {"rank": rank, "entry": {"id": "s9"}, "ok": False, "error": core_manifest.RESERVED_ERROR,
            "relative_path": f"transcripts/{rank:03d}_x.md", "updated_at": "T"}


@pytest.mark.parametrize("content_type,title", [("summit", "Conf"), ("series", "Show")])
def test_旧占位行_任务照常跑完_索引正常_变成普通失败行(tmp_path, content_type, title):
    out = tmp_path / title
    _write(out, {"content_type": content_type, "entries": {"s9": _leftover()}})
    # 崩之前文字记录已经写了（文件不在的话，开头修路径那一步会把它改成「产物文件缺失」的失败行，同样不是占位行）
    os.makedirs(out / "transcripts", exist_ok=True)
    (out / "transcripts" / "005_x.md").write_text("# x\n")
    res = _run(tmp_path, [_entry(publish_date="20261101")], hook=lambda: None, title=title,
               content_type=content_type)
    assert not res["stopped"] and os.path.isfile(res["index_path"])
    row = _disk(out)["entries"]["s9"]
    assert not core_manifest.is_reserved(row) and row["ok"] is False
    assert row["error"] == core_manifest.INTERRUPTED_ERROR and row["rank"] == 5
    assert row["relative_path"] == "transcripts/005_x.md"
    assert _disk(out)["entries"]["s1"]["ok"] is True


def test_旧占位行_文件没写就崩的_也变成普通失败行(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"content_type": "summit", "entries": {"s9": _leftover()}})
    res = _run(tmp_path, [_entry()], hook=lambda: None)
    assert os.path.isfile(res["index_path"])
    row = _disk(out)["entries"]["s9"]
    assert not core_manifest.is_reserved(row) and row["ok"] is False and row["rank"] == 5


def test_总览页_遇到别处的占位行不报错():
    rows = [{"rank": 1, "entry": {"id": "s9"}, "ok": False, "error": core_manifest.RESERVED_ERROR}]
    assert "s9" in pipeline.render_index_md("Conf", URL, None, rows)


def test_写完这一条的事务出错_占位行照样放掉(tmp_path):
    out = tmp_path / "Conf"
    _write(out, {"entries": {}})
    real = core_manifest.update

    def flaky(folder, fn, **k):
        if getattr(fn, "__name__", "") == "write":     # finalize_row 的那个事务
            raise OSError("磁盘写不进去")
        return real(folder, fn, **k)

    with mock.patch.object(core_manifest, "update", side_effect=flaky):
        with pytest.raises(OSError):
            _run(tmp_path, [_entry()], hook=lambda: None)
    assert "s1" not in _disk(out)["entries"]


@pytest.mark.parametrize("merged", [None, ["old"]], ids=["没记并入", "记了并入"])
def test_单集笔记和节目总结只看本任务处理的行(tmp_path, merged):
    out = tmp_path / "Show"
    data = {"content_type": "series", "entries": {"old": _other_row("old", 1, note_relative_path="notes/old.md")}}
    if merged is not None:
        data["summary_merged_ids"] = merged
    _write(out, data)

    def other_writer():
        def fn(m):
            m["entries"]["old"]["summary"] = {"tldr": "别处改的小结", "body": ""}
            m["entries"]["x"] = _other_row("x", 9)
        core_manifest.update(str(out), fn)

    seen = {}
    real_notes, real_refresh = pipeline.write_episode_notes, pipeline._refresh_overall_summary

    def notes(*a, **k):
        seen["overwrite"] = set(k.get("overwrite_ids") or ())
        return real_notes(*a, **k)

    def refresh(*a, **k):
        seen["new"] = {r["entry"]["id"] for r in k.get("new_rows") or []}
        return real_refresh(*a, **k)

    with mock.patch.object(pipeline, "write_episode_notes", side_effect=notes), \
         mock.patch.object(pipeline, "_refresh_overall_summary", side_effect=refresh):
        _run(tmp_path, [_entry(publish_date="20261101")], hook=other_writer, title="Show", content_type="series")
    assert seen["overwrite"] == {"s1"}
    assert seen["new"] == {"s1"}
