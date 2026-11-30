"""信息文章在处理记录里的那一行（core/feed_ledger.py）：删除标记、放回原处、跟上标题和摘要，旧副本盖不回去。"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apps.summit2md import pipeline, tracking
from core import feed_ledger, summit_dates
from core import manifest as core_manifest
from core import settings as core_settings


def _row(eid, name, title="标题"):
    return {"rank": 1, "entry": {"id": eid, "title": title, "url": f"https://x/{eid}", "source_type": "rss",
                                 "publish_date": "20261101"},
            "ok": True, "error": None, "relative_path": name, "speech_relative_path": None,
            "summary": {"tldr": "一句话", "body": "要点", "topics": ["t"]}, "truncated": False}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    # 处理记录的锁跟着设置文件走：指到临时目录，不碰真的 ~/.spark
    monkeypatch.setenv(core_settings.SETTINGS_ENV, str(tmp_path / "settings" / "settings.json"))
    d = tmp_path / "Spark" / "信息跟进" / "AI Insider"
    d.mkdir(parents=True)
    (d / "20261101_A.md").write_text("# A\n", encoding="utf-8")
    (d / "20261101_B.md").write_text("# B\n", encoding="utf-8")
    (d / ".manifest.json").write_text(json.dumps({"entries": {
        "e1": _row("e1", "20261101_A.md", "A"), "e2": _row("e2", "20261101_B.md", "B")}}), encoding="utf-8")
    return str(d)


def _rows(folder):
    with open(os.path.join(folder, ".manifest.json"), encoding="utf-8") as f:
        return json.load(f)["entries"]


def test_删除后一行的样子_entry和摘要留着(folder):
    assert feed_ledger.mark_deleted(folder, "20261101_A.md")
    row = _rows(folder)["e1"]
    assert row["ok"] is False and row["no_content"] is True and row["deleted"] is True
    assert row["deleted_path"] == "20261101_A.md" and row["relative_path"] is None
    assert row["entry"]["title"] == "A" and row["summary"]["tldr"] == "一句话"
    assert _rows(folder)["e2"]["ok"] is True, "别的行不动"
    assert not feed_ledger.mark_deleted(folder, "20261101_A.md"), "标过的不再标"
    assert not feed_ledger.mark_deleted(folder, "没有这篇.md")
    assert feed_ledger.row_for(folder, "20261101_A.md")["id"] == "e1", "删掉的按 deleted_path 也找得到"
    assert feed_ledger.is_deleted(folder, "e1") and not feed_ledger.is_deleted(folder, "e2")


def test_没有处理记录时什么都不做(tmp_path, monkeypatch):
    monkeypatch.setenv(core_settings.SETTINGS_ENV, str(tmp_path / "settings.json"))
    d = tmp_path / "空"
    d.mkdir()
    assert feed_ledger.row_for(str(d), "a.md") is None
    assert not feed_ledger.mark_deleted(str(d), "a.md")
    assert not feed_ledger.patch_cache(str(d), "a.md", title="x")
    assert not os.path.exists(d / ".manifest.json")


def test_处理记录坏了不拿空的盖掉(folder):
    path = os.path.join(folder, ".manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write("{坏的")
    with pytest.raises(core_manifest.ManifestCorrupt):
        feed_ledger.mark_deleted(folder, "20261101_A.md")
    assert open(path, encoding="utf-8").read() == "{坏的"
    assert not feed_ledger.patch_file(os.path.join(folder, "20261101_A.md"), title="x")


def test_放回原处恢复成ok(folder):
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    assert feed_ledger.revive(folder, "20261101_A.md")
    row = _rows(folder)["e1"]
    assert row["ok"] is True and row["relative_path"] == "20261101_A.md" and row["error"] is None
    assert not {"deleted", "deleted_path", "no_content"} & set(row)
    assert not feed_ledger.revive(folder, "20261101_A.md"), "没删的不用恢复"


def test_改名和重写摘要跟上缓存_别的键不动(folder):
    assert feed_ledger.patch_cache(folder, "20261101_A.md", title="新名字", summary={"tldr": "新一句", "body": "新要点"})
    row = _rows(folder)["e1"]
    assert row["entry"]["title"] == "新名字"
    assert row["summary"] == {"tldr": "新一句", "body": "新要点", "topics": ["t"]}
    assert not feed_ledger.patch_cache(folder, "20261101_A.md", title="新名字"), "没变不写"
    assert feed_ledger.patch_file(os.path.join(folder, "20261101_B.md"), title="B2")
    assert _rows(folder)["e2"]["entry"]["title"] == "B2"


def test_批量任务手里的旧副本存回去_删掉的行还是删掉的(folder):
    stale = pipeline._load_manifest(folder)          # 任务开始时读的
    feed_ledger.mark_deleted(folder, "20261101_A.md")  # 这时在阅读页上删了一篇
    stale["entries"]["e2"]["error"] = "任务改的"       # 任务改了别的行、整份存回去
    stale["entries"]["e3"] = _row("e3", "20261101_C.md")
    pipeline._save_manifest(folder, stale)
    rows = _rows(folder)
    assert rows["e1"]["deleted"] is True and rows["e1"]["ok"] is False and rows["e1"]["relative_path"] is None
    assert rows["e2"]["error"] == "任务改的" and "e3" in rows, "任务自己的改动照存"
    assert stale["entries"]["e1"]["deleted"] is True, "内存里那份也跟上，以后再存也一致"


def test_旧副本里是删掉的_磁盘上已经放回原处_以磁盘为准(folder):
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    stale = pipeline._load_manifest(folder)
    feed_ledger.revive(folder, "20261101_A.md")
    pipeline._save_manifest(folder, stale)
    assert _rows(folder)["e1"]["ok"] is True and "deleted" not in _rows(folder)["e1"]


def test_删掉的不再列进新内容(folder):
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    sub = {"folder": folder, "kind": "rss"}
    entries = [{"id": "e1", "title": "A", "url": "https://x/e1"}, {"id": "e9", "title": "新", "url": "https://x/e9"}]
    assert [e["id"] for e in tracking.find_new(sub, entries)] == ["e9"]


def test_手机交来删掉的那条不再建回来(folder):
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    os.remove(os.path.join(folder, "20261101_A.md"))   # 测试自己的临时文件：当它已经进了废纸篓
    msg = tracking.save_item(folder, {"id": "e1", "title": "A"}, {"tldr": "x", "body": ""}, "20261101_A.md", "# A\n")
    assert "删掉了" in msg
    assert not os.path.exists(os.path.join(folder, "20261101_A.md"))
    assert _rows(folder)["e1"]["deleted"] is True


def test_处理这条时它被删了_不写文件也不改成ok(folder, monkeypatch):
    from core import sources
    from tests import test_track_translate as ttt
    sub = {"folder": folder, "name": "AI Insider", "kind": "rss"}
    entry = ttt.entry(title="A")
    deleted = []
    # 已有的一篇是剪藏写法（夹具里的「# A」是认不出的旧文件，重做时会原样留着、不调模型）
    with open(os.path.join(folder, "20261101_A.md"), "w", encoding="utf-8") as f:
        f.write('---\ntitle: "A"\nsource: "AI Insider"\nurl: "https://x/e1"\nclipped: 2026-11-01\n---\n\n# A\n\n'
                '## 正文\n\n旧正文。\n\n[阅读原文](https://x/e1)\n')

    def llm(prompt, *a, **kw):
        if not deleted:
            # 模型跑的时候用户在阅读页删了这篇：文件进废纸篓（这里直接挪走测试的临时文件），处理记录标上
            os.replace(os.path.join(folder, "20261101_A.md"), os.path.join(folder, "..", "trash_A.md"))
            deleted.append(feed_ledger.mark_deleted(folder, "20261101_A.md"))
        return ttt.numbered_reply(prompt) if ttt.is_translate(prompt) else "TLDR: 一句话\n- 要点"
    monkeypatch.setattr(pipeline, "_cached_summarize", llm)
    monkeypatch.setattr(sources, "_fetch_generic_article_paragraphs", lambda url: None)
    monkeypatch.setattr(sources, "_fetch_generic_article_body", lambda url: None)   # 写成剪藏写法时取文章页走这个
    res = tracking.process_item(sub, entry, llm=ttt.LLM, summary_length="medium", max_chars=0)
    assert deleted == [True]
    assert not res["ok"] and "删掉了" in res["error"]
    assert not os.path.exists(os.path.join(folder, "20261101_A.md"))
    assert _rows(folder)["e1"]["deleted"] is True


def test_删掉的行换了id挪到新id下_不留两行(folder):
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    # 源里这篇换了 id（链接一样）：处理前把旧记录挪到新 id 下（tracking._adopt_moved → pipeline.adopt_moved_entries）
    moves = tracking._adopt_moved(folder, [{"id": "e1-new", "title": "A", "url": "https://x/e1", "source_type": "rss"},
                                           {"id": "e2", "title": "B", "url": "https://x/e2", "source_type": "rss"}])
    assert moves == {"e1": "e1-new"}
    rows = _rows(folder)
    assert "e1" not in rows and rows["e1-new"]["deleted"] is True and rows["e1-new"]["entry"]["id"] == "e1-new"
    assert feed_ledger.revive(folder, "20261101_A.md") and _rows(folder)["e1-new"]["ok"] is True


def test_旧副本存回时_删掉的行在内存里已经挪了id_也不留两行(folder):
    stale = pipeline._load_manifest(folder)
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    pipeline.adopt_moved_entries(stale, [{"id": "e1-new", "title": "A", "url": "https://x/e1", "source_type": "rss"},
                                         {"id": "e2", "title": "B", "url": "https://x/e2", "source_type": "rss"}])
    pipeline._save_manifest(folder, stale)
    rows = _rows(folder)
    assert "e1" not in rows and rows["e1-new"]["deleted"] is True
    assert rows["e1-new"]["entry"]["id"] == "e1-new" and rows["e1-new"]["relative_path"] is None


def test_手机交来的一条跟电脑上删除同时到_不会记成ok而文件在废纸篓(folder, monkeypatch):
    """save_item 写完文件、还没记处理记录时，电脑上删了这篇：删除要等 save_item 记完再做，最后这一行是删掉的。"""
    import threading
    from core import atomic
    trash = os.path.join(folder, "..", "trash")
    os.makedirs(trash)
    name = "20261102_C.md"
    real_write = atomic.write_text
    started = threading.Event()

    def delete():   # 同 remote_tasks._delete_file：拿着处理记录的锁移进废纸篓、标上删除
        started.set()
        with summit_dates.manifest_lock(folder):
            os.replace(os.path.join(folder, name), os.path.join(trash, name))
            feed_ledger.mark_deleted(folder, name)
    worker = threading.Thread(target=delete)

    def write_then_delete(path, text, *a, **kw):
        real_write(path, text, *a, **kw)
        if path.endswith(name) and not worker.is_alive():
            worker.start()
            assert started.wait(2)
            worker.join(0.3)   # 不拿锁的话这时删除已经做完了
    monkeypatch.setattr(tracking.atomic, "write_text", write_then_delete)
    msg = tracking.save_item(folder, {"id": "e3", "title": "C"}, {"tldr": "x", "body": ""}, name, "# C\n")
    worker.join(5)
    assert "存进了笔记库" in msg and not worker.is_alive()
    row = _rows(folder)["e3"]
    assert row["deleted"] is True and row["ok"] is False and row["deleted_path"] == name
    assert not os.path.exists(os.path.join(folder, name)) and os.path.exists(os.path.join(trash, name))
