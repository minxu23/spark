"""信息订阅第一次检查只收最新 10 篇，记下积压界线，以后比界线早的旧文章不再列出来（2026-12-04 用户定）。"""
import json
import os
from unittest import mock

from apps.summit import tracking


def _entries(n):
    # 第 i 条是 2026-11-(30-i)，从新到旧
    return [{"id": f"e{i}", "title": f"T{i}", "url": f"https://e.com/{i}", "publish_date": f"202611{30 - i:02d}"}
            for i in range(n)]


def _sub(tmp_path, **kw):
    folder = tmp_path / "信息" / "某博客"
    folder.mkdir(parents=True)
    return dict({"id": "s1", "name": "某博客", "folder": str(folder), "kind": "track", "source_type": "rss",
                 "url": "https://e.com/feed"}, **kw)


def _manifest(sub, rows):
    with open(os.path.join(sub["folder"], ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": rows}, f)


def test_一条都没处理过又没界线_只列最新10篇(tmp_path):
    sub = _sub(tmp_path)
    got = tracking.find_new(sub, _entries(25))
    assert [e["id"] for e in got] == [f"e{i}" for i in range(10)]


def test_记下界线以后_比界线早又没碰过的不列_失败过的和没日期的照列(tmp_path):
    sub = _sub(tmp_path, backlog_cutoff="20261121", backlog_skip=[])   # e0..e9 在界线上或之后
    _manifest(sub, {"e0": {"ok": True, "relative_path": "a.md"}, "e20": {"ok": False, "error": "抓不到"}})
    entries = _entries(25) + [{"id": "nodate", "title": "N", "url": "https://e.com/n"}]
    got = {e["id"] for e in tracking.find_new(sub, entries)}
    assert got == {f"e{i}" for i in range(1, 10)} | {"e20", "nodate"}


def test_界线取第10篇那天_处理过的和播客不记(tmp_path):
    sub = _sub(tmp_path)
    assert tracking.first_check_cutoff(sub, _entries(25), today="20261204") == ("20261121", [])
    assert tracking.first_check_cutoff(sub, _entries(3), today="20261204") == ("20261128", [])
    assert tracking.first_check_cutoff(dict(sub, backlog_cutoff="20260101"), _entries(25)) is None
    assert tracking.first_check_cutoff(dict(sub, kind="podcast"), _entries(25)) is None
    _manifest(sub, {"e0": {"ok": True, "relative_path": "a.md"}})
    assert tracking.first_check_cutoff(sub, _entries(25)) is None, "处理过的订阅行为不变"


def test_有处理记录又没界线的老订阅_照旧全列(tmp_path):
    sub = _sub(tmp_path)
    _manifest(sub, {"e0": {"ok": True, "relative_path": "a.md"}})
    assert len(tracking.find_new(sub, _entries(25))) == 24


def test_检查时把界线写进订阅_这次只报10篇(tmp_path):
    sub = _sub(tmp_path, id="first-check-s1")
    tracking._list_cache.clear()
    with mock.patch.object(tracking, "list_entries", return_value={"entries": _entries(25)}), \
         mock.patch.object(tracking.store, "update") as up, mock.patch.object(tracking.store, "touch_checked"):
        got = tracking.check(sub, fresh=True)
    assert got["error"] is None and got["new_count"] == 10
    up.assert_called_once_with("first-check-s1", {"backlog_cutoff": "20261121", "backlog_skip": []})


def _same_day(n, day="20261201"):
    return [{"id": f"d{i}", "title": f"D{i}", "url": f"https://e.com/d{i}", "publish_date": day} for i in range(n)]


def test_同一天发了40篇_第一次和第二次都只列那10篇(tmp_path):
    sub = _sub(tmp_path)
    cut, skip = tracking.first_check_cutoff(sub, _same_day(40), today="20261204")
    keep = [f"d{i}" for i in range(10)]
    assert cut == "20261201" and skip == [f"d{i}" for i in range(10, 40)]
    sub = dict(sub, backlog_cutoff=cut, backlog_skip=skip)
    assert [e["id"] for e in tracking.find_new(sub, _same_day(40))] == keep
    newer = [{"id": "n1", "title": "N", "url": "https://e.com/n1", "publish_date": "20261202"}]
    assert {e["id"] for e in tracking.find_new(sub, newer + _same_day(40))} == set(keep) | {"n1"}


def test_界线不晚于今天_日期写在将来也不会藏住以后的新文章(tmp_path):
    sub = _sub(tmp_path)
    entries = [{"id": "f", "title": "F", "url": "https://e.com/f", "publish_date": "20990101"},
               {"id": "u", "title": "U", "url": "https://e.com/u"}]
    cut, skip = tracking.first_check_cutoff(sub, entries, today="20261204")
    assert cut == "20261204" and skip == []
    later = [{"id": "x", "title": "X", "url": "https://e.com/x", "publish_date": "20261205"},
             {"id": "t", "title": "T", "url": "https://e.com/t", "publish_date": "20261204"}]
    got = {e["id"] for e in tracking.find_new(dict(sub, backlog_cutoff=cut, backlog_skip=skip), later + entries)}
    assert got == {"x", "t", "f", "u"}, "界线那天后来发的照列"


def test_大流量源今天发了15篇_晚些时候再发的同一天文章照列(tmp_path):
    sub = _sub(tmp_path)
    first = _same_day(15, "20261204")
    cut, skip = tracking.first_check_cutoff(sub, first, today="20261204")
    assert cut == "20261204" and skip == [f"d{i}" for i in range(10, 15)]
    later = [{"id": "late", "title": "L", "url": "https://e.com/late", "publish_date": "20261204"}]
    got = {e["id"] for e in tracking.find_new(dict(sub, backlog_cutoff=cut, backlog_skip=skip), later + first)}
    assert got == {f"d{i}" for i in range(10)} | {"late"}


def test_前10篇日期都在将来_今天的文章不进跳过名单(tmp_path):
    sub = _sub(tmp_path)
    future = [{"id": f"f{i}", "title": "F", "url": f"https://e.com/f{i}", "publish_date": "20990101"} for i in range(10)]
    today = [{"id": f"t{i}", "title": "T", "url": f"https://e.com/t{i}", "publish_date": "20261204"} for i in range(3)]
    cut, skip = tracking.first_check_cutoff(sub, future + today, today="20261204")
    assert cut == "20261204" and skip == []
    got = {e["id"] for e in tracking.find_new(dict(sub, backlog_cutoff=cut, backlog_skip=skip), future + today)}
    assert {"t0", "t1", "t2"} <= got


def test_界线真的存进订阅列表_用真的订阅存储(tmp_path):
    """不替换 store.update：_EDITABLE_FIELDS 里少了这两个字段时，订阅列表会静默丢掉它们。"""
    from core import subscriptions_store as store
    loc = store.Location(str(tmp_path / "subs.json"), str(tmp_path / "locks"))
    out = tmp_path / "Spark"
    out.mkdir()
    sub = store.add(url="https://e.com/feed", name="某博客", category="", output_dir=str(out),
                    source_type="rss", kind="track", location=loc)
    os.makedirs(sub["folder"], exist_ok=True)
    tracking._list_cache.clear()
    with mock.patch.object(tracking, "list_entries", return_value={"entries": _same_day(15, "20261201")}):
        got = tracking.check(sub, fresh=True, subscriptions=loc, manifest_locks_dir=str(tmp_path / "mlocks"))
    assert got["error"] is None and got["new_count"] == 10
    saved = store.get(sub["id"], location=loc)
    assert saved["backlog_cutoff"] == "20261201" and saved["backlog_skip"] == [f"d{i}" for i in range(10, 15)]


def test_换源时清空积压界线(monkeypatch):
    from apps.summit import server
    from core import subscriptions_store as store
    sub = store.add(url="https://e.com/old", name="旧源", category="", output_dir="/tmp/_x_unused",
                    source_type="rss", kind="track")
    store.update(sub["id"], {"backlog_cutoff": "20261201", "backlog_skip": ["a"]})
    monkeypatch.setattr(server.pipeline, "fetch_playlist", lambda url, light=True: {"entries": []})
    monkeypatch.setattr(server, "_guess_source_type", lambda url, result: "rss")
    r = server.app.test_client().patch(f"/api/subscriptions/{sub['id']}", json={"url": "https://e.com/new"})
    assert r.status_code == 200
    saved = store.get(sub["id"])
    assert saved["url"] == "https://e.com/new" and saved["backlog_cutoff"] == "" and saved["backlog_skip"] == []
