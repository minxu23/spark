"""/ 的只读数据接口（D4）：订阅、标签索引、相关推荐。

笔记库、订阅文件、SPARK_HOME 都在临时目录里。不联网。
"""

import json
import os
from datetime import datetime

import pytest
from werkzeug.test import Client

from apps.reader import server as reader_server
from core import cable_sync, readlog, related_store, subscriptions_store, tags
from core.api_v1 import app as api_app
from core.api_v1 import credentials, device
from core.services import sources as sources_service

H = {"Host": "127.0.0.1:8760"}
HOME_DIR = os.path.expanduser("~")


@pytest.fixture
def vault_dir(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    (v / "Spark" / "剪藏").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subs.json"))
    return v


@pytest.fixture
def local(vault_dir):
    return api_app.create_app(api_app.LOCAL).test_client()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _seed(vault_dir):
    _write(vault_dir / "Spark" / "剪藏" / "a.md", "# a\n")
    _write(vault_dir / "Spark" / "剪藏" / "b.md", "# b\n")
    tags.update(str(vault_dir), lambda d: (d["aliases"].update({"ai": "AI"}),
                                           d["kinds"].update({"AI": "tech"}),
                                           d["docs"].update({"剪藏/a.md": ["AI"]}),
                                           d["sources"].update({"信息跟进/x": "新闻"})))
    related_store_data = {"version": 1, "docs": {
        "剪藏/a.md": [{"p": "剪藏/b.md", "r": "共同：AI"}, {"p": "剪藏/gone.md", "r": "共同：x"}]}}
    _write(vault_dir / "Spark" / ".related.json", related_store.dumps(related_store_data))


def _walk_strings(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield k
            yield from _walk_strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk_strings(v)
    elif isinstance(x, str):
        yield x


def _no_abs(resp, *extra):
    text = resp.get_data(as_text=True)
    assert HOME_DIR not in text
    for bad in extra:
        assert str(bad) not in text
    for s in _walk_strings(resp.get_json()):
        assert not s.startswith("/") and not s.startswith("~"), s


# ---------------------------------------------------------------- 订阅

def _add_subs(vault_dir, tmp_path):
    inside = vault_dir / "Spark" / "播客" / "节目甲"
    outside = tmp_path / "elsewhere" / "节目乙"
    a = subscriptions_store.add(url="https://example.com/a.xml", name="节目甲", category="",
                                output_dir=str(vault_dir), source_type="rss", kind="podcast")
    b = subscriptions_store.add(url="https://example.com/b.xml", name="节目乙", category="新闻",
                                output_dir=str(vault_dir), source_type="rss", kind="track")
    subscriptions_store.update(a["id"], {"folder": str(inside)})
    subscriptions_store.update(b["id"], {"folder": str(outside)})
    return inside, outside


def test_订阅_和导出函数给手机的一样_文件夹相对笔记库(local, vault_dir, tmp_path):
    inside, outside = _add_subs(vault_dir, tmp_path)
    r = local.get("/subscriptions", headers=H)
    assert r.status_code == 200
    got = r.get_json()["subscriptions"]
    assert got == cable_sync.export_subscriptions(str(vault_dir))
    by = {s["name"]: s for s in got}
    assert by["节目甲"]["folder"] == "Spark/播客/节目甲"
    assert by["节目乙"]["folder"] == ""      # 在笔记库外面的留空
    assert set(by["节目甲"]) >= {"id", "name", "url", "kind", "source_type", "category", "folder", "ignored_ids",
                                 "skip_shorts"}
    _no_abs(r, tmp_path, vault_dir)


def test_订阅_走导出函数(local, vault_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(cable_sync, "export_subscriptions", lambda root: calls.append(root) or [{"id": "s1"}])
    r = local.get("/subscriptions", headers=H)
    assert r.get_json() == {"subscriptions": [{"id": "s1"}]}
    assert calls == [str(vault_dir)]


def test_订阅_没有订阅是空列表(local):
    assert local.get("/subscriptions", headers=H).get_json() == {"subscriptions": []}


# ---------------------------------------------------------------- 标签

def test_标签_和tags_load一致且格式同文件(local, vault_dir, tmp_path):
    _seed(vault_dir)
    r = local.get("/tags", headers=H)
    body = r.get_json()
    idx = tags.load(str(vault_dir))
    assert body == {"version": 1, "aliases": idx["aliases"], "kinds": idx["kinds"], "docs": idx["docs"],
                    "sources": idx["sources"]}
    assert body["aliases"] == {"ai": "AI"} and body["docs"] == {"剪藏/a.md": ["AI"]}
    _no_abs(r, tmp_path)


def test_标签_没有文件是空表(local):
    assert local.get("/tags", headers=H).get_json() == {
        "version": 1, "aliases": {}, "kinds": {}, "docs": {}, "sources": {}}


def test_标签_坏文件是空表(local, vault_dir):
    _write(vault_dir / "Spark" / ".tags.json", "{not json")
    assert local.get("/tags", headers=H).get_json()["docs"] == {}


# ---------------------------------------------------------------- 相关推荐

def test_相关_整份和related_load一致(local, vault_dir):
    _seed(vault_dir)
    r = local.get("/related", headers=H)
    assert r.get_json() == related_store.load(str(vault_dir))


def test_相关_一篇的推荐_路径相对笔记库_缺的跳过(local, vault_dir, tmp_path):
    _seed(vault_dir)
    r = local.get("/related", query_string={"path": "Spark/剪藏/a.md"}, headers=H)
    assert r.status_code == 200
    assert r.get_json() == {"path": "Spark/剪藏/a.md",
                            "items": [{"path": "Spark/剪藏/b.md", "reason": "共同：AI"}]}
    _no_abs(r, tmp_path, vault_dir)


def test_相关_不是条目_不在Spark下_都是空列表(local, vault_dir):
    _seed(vault_dir)
    for p in ("Spark/剪藏/b.md", "Spark/剪藏/none.md", "其他/a.md", "Spark"):
        r = local.get("/related", query_string={"path": p}, headers=H)
        assert r.status_code == 200 and r.get_json()["items"] == [], p


def test_相关_没有文件是空列表(local):
    r = local.get("/related", query_string={"path": "Spark/剪藏/a.md"}, headers=H)
    assert r.status_code == 200 and r.get_json()["items"] == []
    assert local.get("/related", headers=H).get_json() == {"version": 1, "docs": {}}


@pytest.mark.parametrize("bad", ["../x.md", "Spark/../../etc/passwd", "/etc/passwd", "Spark/.tags.json",
                                 "C:/x", "~/x", "Spark\\a.md", "", "a//b"])
def test_相关_路径越界被拒(local, vault_dir, bad):
    _seed(vault_dir)
    r = local.get("/related", query_string={"path": bad}, headers=H)
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "bad_path"


def test_相关_指向库外的符号链接被拒(local, vault_dir, tmp_path):
    _seed(vault_dir)
    out = tmp_path / "outside"
    out.mkdir()
    os.symlink(out, vault_dir / "Spark" / "link")
    r = local.get("/related", query_string={"path": "Spark/link/a.md"}, headers=H)
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_path"


def test_相关_推荐里写了越界路径的那一条丢掉(local, vault_dir, tmp_path):
    _seed(vault_dir)
    _write(tmp_path / "secret.md", "x")
    data = {"version": 1, "docs": {"剪藏/a.md": [{"p": "../../secret.md", "r": "x"},
                                                 {"p": "剪藏/b.md", "r": "ok"}]}}
    _write(vault_dir / "Spark" / ".related.json", related_store.dumps(data))
    r = local.get("/related", query_string={"path": "Spark/剪藏/a.md"}, headers=H)
    assert r.get_json()["items"] == [{"path": "Spark/剪藏/b.md", "reason": "ok"}]


# ---------------------------------------------------------------- 来源目录

@pytest.mark.parametrize("name, latest, expected", [
    ("NVIDIA GTC 2026", 0.0, 2026),
    ("2025 NeurIPS 精选", 0.0, 2025),
    ("WWDC2024", 0.0, 2024),
    ("Sequoia AI Ascent", datetime(2025, 5, 10, 12, 0).timestamp(), 2025),
    ("Sequoia AI Ascent", 0.0, None),
    ("1024 演讲 2025", 0.0, 2025),
    ("2024-2025 AI 峰会", 0.0, 2025),
    ("2025 峰会（含 2024 回顾）", 0.0, 2025),
    ("会议 20260101", datetime(2024, 8, 1, 12, 0).timestamp(), 2024),
])
def test_来源_会议年份推导(name, latest, expected):
    assert sources_service.summit_year(name, latest) == expected


def _seed_sources(vault_dir):
    # 1. 播客：2 期（1 期读了整理稿、1 期未读）+ 1 篇未归档（不计入 count/unread）
    pod = vault_dir / "Spark" / "播客" / "节目甲"
    _write(pod / "notes" / "001_a.md", "# A 小结\n")
    _write(pod / "speech" / "001_a.md", "# A 整理稿\n")
    _write(pod / "notes" / "002_b.md", "# B 小结\n")
    _write(pod / "notes" / "unfiled.md", "# 未归档\n")
    _write(pod / ".manifest.json", json.dumps({
        "content_type": "series",
        "entries": {
            "e1": {"ok": True, "entry": {"title": "第一期", "publish_date": "20261101"},
                   "note_relative_path": "notes/001_a.md",
                   "speech_relative_path": "speech/001_a.md"},
            "e2": {"ok": True, "entry": {"title": "第二期", "publish_date": "20261102"},
                   "note_relative_path": "notes/002_b.md"},
        },
    }, ensure_ascii=False))
    sub_pod = subscriptions_store.add(url="https://example.com/pod.xml", name="节目甲",
                                      category="AI 与工程", output_dir=str(vault_dir),
                                      source_type="rss", kind="podcast")
    subscriptions_store.update(sub_pod["id"], {"folder": str(pod)})

    # 2. 信息源：2 篇文章（1 已读、1 未读）+ 1 篇散文档（未读）
    trk = vault_dir / "Spark" / "信息跟进" / "博客乙"
    _write(trk / "2026-11-01_a1.md", "---\ntitle: 文章一\npublished: 2026-11-01\n---\n正文一\n")
    _write(trk / "2026-11-02_a2.md", "---\ntitle: 文章二\npublished: 2026-11-02\n---\n正文二\n")
    _write(trk / "2026-11-03_loose.md", "---\ntitle: 散文档\n---\n散文档正文\n")
    _write(trk / ".manifest.json", json.dumps({
        "entries": {
            "a1": {"ok": True, "entry": {"title": "文章一", "publish_date": "20261101"},
                   "relative_path": "2026-11-01_a1.md"},
            "a2": {"ok": True, "entry": {"title": "文章二", "publish_date": "20261102"},
                   "relative_path": "2026-11-02_a2.md"},
        },
    }, ensure_ascii=False))
    sub_trk = subscriptions_store.add(url="https://example.com/blog.xml", name="博客乙",
                                      category="工程笔记", output_dir=str(vault_dir),
                                      source_type="rss", kind="track")
    subscriptions_store.update(sub_trk["id"], {"folder": str(trk)})

    # 3. 会议（名称带年份）+ 专题子目录（不上列表）
    sum1 = vault_dir / "Spark" / "会议" / "NVIDIA GTC 2026"
    _write(sum1 / "notes" / "001_k.md", "# Keynote\n")
    _write(sum1 / "notes" / "002_s.md", "# Session\n")
    _write(sum1 / ".manifest.json", json.dumps({
        "content_type": "summit",
        "entries": {
            "s1": {"ok": True, "entry": {"title": "Keynote", "publish_date": "20260318"},
                   "note_relative_path": "notes/001_k.md"},
            "s2": {"ok": True, "entry": {"title": "Session", "publish_date": "20260319"},
                   "note_relative_path": "notes/002_s.md"},
        },
    }, ensure_ascii=False))
    topic = sum1 / "topics" / "AI"
    _write(topic / "notes" / "001_t.md", "# Topic\n")
    _write(topic / ".manifest.json", json.dumps({
        "content_type": "summit",
        "entries": {"t1": {"ok": True, "entry": {"title": "Topic", "publish_date": "20260318"},
                           "note_relative_path": "notes/001_t.md"}},
    }, ensure_ascii=False))

    # 4. 会议（名称不带年份，用最近更新年份）
    sum2 = vault_dir / "Spark" / "会议" / "Sequoia AI Ascent"
    sum2_note = sum2 / "notes" / "001_open.md"
    _write(sum2_note, "# Opening\n")
    _write(sum2 / ".manifest.json", json.dumps({
        "content_type": "summit",
        "entries": {"o1": {"ok": True, "entry": {"title": "Opening", "publish_date": "20250501"},
                           "note_relative_path": "notes/001_open.md"}},
    }, ensure_ascii=False))
    ts_2025 = datetime(2025, 5, 10, 12, 0).timestamp()
    os.utime(sum2_note, (ts_2025, ts_2025))

    # 写入阅读记录：播客第一期只读了整理稿（应算已读）；博客乙文章一已读
    readlog.merge([
        {"id": "r1", "at": 1793600001.0, "source": "desktop", "path": "Spark/播客/节目甲/speech/001_a.md"},
        {"id": "r2", "at": 1793600002.0, "source": "desktop", "path": "Spark/信息跟进/博客乙/2026-11-01_a1.md"},
    ])


def test_来源_字段完整且未读数与阅读页完全一致(local, vault_dir, tmp_path):
    _seed_sources(vault_dir)
    r = local.get("/sources", headers=H)
    assert r.status_code == 200
    sources = r.get_json()["sources"]
    _no_abs(r, tmp_path, vault_dir)

    by_rel = {s["rel"]: s for s in sources}
    assert set(by_rel) == {
        "播客/节目甲",
        "信息跟进/博客乙",
        "会议/NVIDIA GTC 2026",
        "会议/Sequoia AI Ascent",
    }
    # 按 latest 降序
    assert [s["latest"] for s in sources] == sorted((s["latest"] for s in sources), reverse=True)

    # 字段核对
    pod = by_rel["播客/节目甲"]
    assert pod["name"] == "节目甲" and pod["kind"] == "series"
    assert pod["count"] == 2 and pod["unread"] == 1
    assert pod["category"] == "AI 与工程" and pod["source_type"] == "rss" and pod["year"] is None

    trk = by_rel["信息跟进/博客乙"]
    assert trk["name"] == "博客乙" and trk["kind"] == "track"
    assert trk["count"] == 3 and trk["unread"] == 2
    assert trk["category"] == "工程笔记" and trk["source_type"] == "rss" and trk["year"] is None

    s1 = by_rel["会议/NVIDIA GTC 2026"]
    assert s1["kind"] == "summit" and s1["count"] == 2 and s1["unread"] == 2
    assert s1["category"] == "" and s1["source_type"] == "" and s1["year"] == 2026

    s2 = by_rel["会议/Sequoia AI Ascent"]
    assert s2["kind"] == "summit" and s2["count"] == 1 and s2["unread"] == 1 and s2["year"] == 2025

    # 强对照：逐个请求阅读页 /api/items?place=<rel>，核对 unread 与 count 完全一致
    reader_client = reader_server.app.test_client()
    for rel in ("播客/节目甲", "信息跟进/博客乙", "会议/NVIDIA GTC 2026", "会议/Sequoia AI Ascent"):
        rr = reader_client.get("/api/items", query_string={"place": rel}, headers=H)
        assert rr.status_code == 200, rel
        items = rr.get_json()["items"]
        assert by_rel[rel]["count"] == len(items), rel
        assert by_rel[rel]["unread"] == sum(1 for it in items if not it["read"]), rel


def test_来源_空笔记库是空列表(local):
    r = local.get("/sources", headers=H)
    assert r.status_code == 200
    assert r.get_json() == {"sources": []}


# ---------------------------------------------------------------- 设备入口

@pytest.fixture
def device_client(vault_dir, tmp_path, monkeypatch):
    home = tmp_path / "spark_home"
    home.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(home))
    return Client(device.wsgi_app()), credentials.device_token()


@pytest.mark.parametrize("path", ["/api/v1/subscriptions", "/api/v1/sources", "/api/v1/tags", "/api/v1/related",
                                  "/api/v1/related?path=Spark/a.md"])
def test_设备入口_没有令牌401_有令牌200(device_client, path):
    c, tok = device_client
    r = c.get(path)
    assert r.status_code == 401 and r.get_json()["error"]["code"] == "unauthorized"
    assert c.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get(path, headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_没有写接口(local):
    for p in ("/subscriptions", "/sources", "/tags", "/related"):
        r = local.post(p, headers={**H, "Idempotency-Key": "k" + p, api_app.CLIENT_VERSION_HEADER: "1"})
        assert r.status_code == 405


def test_全部响应不含本机绝对路径(local, vault_dir, tmp_path):
    _seed(vault_dir)
    _add_subs(vault_dir, tmp_path)
    _seed_sources(vault_dir)
    for p in ("/subscriptions", "/sources", "/tags", "/related",
              "/related?path=Spark/剪藏/a.md", "/related?path=../x"):
        r = local.get(p, headers=H)
        text = r.get_data(as_text=True)
        assert str(tmp_path) not in text and HOME_DIR not in text, p
