"""云端 v0.3 第 a 批：会议、论文分类订阅（temp/cloud-分类订阅和广场-spec.md 第 1、2 节，第 8 节「分类订阅」）。

核对：
- --kind meetings / papers 加得上；subscriptions.json 里 kind 是 podcast / track，cloud_kind 是 meetings / papers；
  存进去时不经过 core 的 normalize_kind（替身：遇到 KINDS 以外的值就抛错并记下）；
- /catalog 和 public_catalog 的 kind 取 cloud_kind；jobs.kind 仍是 podcast / track；
- 会议：输出在 会议/<订阅名>/，处理记录 content_type = summit；
- 论文：假订阅源列 12 篇，第一天只处理最新 5 篇；第二天来 3 篇新的，只处理这 3 篇；输出在 论文/<订阅名>/，PDF 在 attachments/；
- 个人版：core/papers 的输出路径、core/subscriptions_store.KINDS 不变；
- /latest 条目种类 meeting / paper；/public/file 给 PDF 发 application/pdf 加 attachment。

数据根目录都在 tmp_path；不联网、不起浏览器、不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import json
import os
import sys
import pathlib
from email.utils import formatdate

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import follows, passwords, service  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.processing import papers_run, seam  # noqa: E402
from cloud.public import admin_requests, catalog, library  # noqa: E402
from cloud.public import subscriptions as public_subs  # noqa: E402
from cloud.worker import jobs, scheduler  # noqa: E402
from core import clips, papers  # noqa: E402
from core import manifest as core_manifest  # noqa: E402
from core import subscriptions_store  # noqa: E402
from tests.test_cloud_api_catalog import EMAIL_A, PW, Client  # noqa: E402
from tests.test_cloud_processing import (  # noqa: E402,F401  （net、data_root 是 fixture）
    FEED_URL, _rss, data_root, install_guards, make_policy, make_worker, net)

PAPER_FEED = "https://papers.example.com/rss"
MEET_FEED = "https://meet.example.com/rss"
BASE = 1764000000   # 2025-11 某天


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """urlguard 的解析换成替身：字面 IP 原样返回，别的主机名都解析到一个公网地址。不真的查 DNS。"""
    import ipaddress

    from cloud.worker import urlguard

    def resolve(host, port):
        try:
            ipaddress.ip_address(host)
            return [host]
        except ValueError:
            return ["93.184.216.34"]
    monkeypatch.setattr(urlguard, "resolve", resolve)


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


def _lib(data_root):
    lib = library.locate(str(data_root))
    library.ensure(lib)
    return lib


def _stored(lib, sid):
    return next(i for i in json.load(open(lib.subscriptions_path, encoding="utf-8")) if i["id"] == sid)


def _paper_items(first: int, last: int) -> list[dict]:
    """编号越大越新：每篇一个 arXiv 摘要页链接。"""
    return [{"title": f"论文{i}", "link": f"https://arxiv.org/abs/2601.{i:05d}",
             "date": formatdate(BASE + i * 86400, usegmt=True)} for i in range(first, last + 1)]


def _fake_fetch(calls: list):
    def fetch(url):
        calls.append(url)
        aid = papers.arxiv_id(url)
        body = "这是论文的正文。" * 80
        article = papers._article(url, f"标题 {aid}", "arXiv", body, published="2025-11-01", authors=["甲", "乙"],
                                  aid=aid, pdf=papers.pdf_name(papers.pdf_url(aid)))
        return article, b"%PDF-1.4 fake " + aid.encode(), []
    return fetch


# ---------------------------------------------------------------- 存储：kind 和 cloud_kind

def test_核心种类不变():
    assert subscriptions_store.KINDS == ("track", "podcast")


def test_normalize_kind返回两个值_不认得的抛错():
    n = public_subs.normalize_kind
    assert n("podcast") == ("podcast", "") and n("track") == ("track", "") and n("INFO") == ("track", "")
    assert n("meetings") == ("podcast", "meetings") and n(" papers ") == ("track", "papers")
    for bad in ("", "meeting", "paper", "其他", None):
        with pytest.raises(public_subs.SubscriptionError):
            n(bad)


def test_加会议和论文订阅_存的是处理方式加cloud_kind_不经过核心normalize_kind(data_root, monkeypatch):
    lib = _lib(data_root)
    seen = []

    def spy(kind):
        seen.append(kind)
        assert kind in subscriptions_store.KINDS, f"云端的种类 {kind!r} 不该走到核心的 normalize_kind"
        return kind

    monkeypatch.setattr(subscriptions_store, "normalize_kind", spy)
    m = public_subs.add(lib, url=MEET_FEED, name="会议甲", kind="meetings", source_type="rss")
    p = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss", max_per_day=7)
    assert (m["kind"], m["cloud_kind"]) == ("podcast", "meetings")
    assert (p["kind"], p["cloud_kind"], p["max_per_day"]) == ("track", "papers", 7)
    assert (_stored(lib, m["id"])["kind"], _stored(lib, m["id"])["cloud_kind"]) == ("podcast", "meetings")
    assert (_stored(lib, p["id"])["kind"], _stored(lib, p["id"])["cloud_kind"]) == ("track", "papers")
    assert set(seen) <= {"podcast", "track"}
    assert m["folder"] == os.path.join(lib.spark_dir, "会议", "会议甲")
    assert p["folder"] == os.path.join(lib.spark_dir, "论文", "论文甲")


def test_普通播客订阅没有cloud_kind(data_root):
    lib = _lib(data_root)
    s = public_subs.add(lib, url=MEET_FEED, name="播客甲", kind="podcast", source_type="rss")
    assert "cloud_kind" not in s and s["folder"] == os.path.join(lib.spark_dir, "播客", "播客甲")
    # 同一个链接可以既订成播客、又订成会议
    m = public_subs.add(lib, url=MEET_FEED, name="会议甲", kind="meetings", source_type="rss")
    assert m["id"] != s["id"]
    with pytest.raises(public_subs.DuplicateSubscription):
        public_subs.add(lib, url=MEET_FEED, name="又一个", kind="meetings", source_type="rss")


def test_max_per_day_只有论文能设_范围1到30(data_root):
    lib = _lib(data_root)
    d = public_subs.add(lib, url=PAPER_FEED, name="论文默认", kind="papers", source_type="rss")
    assert d["max_per_day"] == 5
    for bad in (0, 31, -1, True, "5"):
        with pytest.raises(public_subs.SubscriptionError):
            public_subs.add(lib, url=PAPER_FEED + str(bad), name="x", kind="papers", source_type="rss", max_per_day=bad)
    with pytest.raises(public_subs.SubscriptionError):
        public_subs.add(lib, url=MEET_FEED, name="x", kind="meetings", source_type="rss", max_per_day=3)
    ok = public_subs.add(lib, url=PAPER_FEED + "/b", name="论文30", kind="papers", source_type="rss", max_per_day=30)
    assert ok["max_per_day"] == 30


def test_管理请求认meetings和papers_其他种类拒掉():
    n = admin_requests.normalize
    got = n("sub_add", {"url": "https://a.example.com/x", "kind": "papers", "max_per_day": 3})
    assert got["kind"] == "papers" and got["max_per_day"] == 3
    assert n("sub_add", {"url": "https://a.example.com/x", "kind": "meetings"})["kind"] == "meetings"
    assert n("sub_add", {"url": "https://a.example.com/x", "kind": "info"})["kind"] == "track"
    with pytest.raises(admin_requests.RequestError):
        n("sub_add", {"url": "https://a.example.com/x", "kind": "meeting"})
    with pytest.raises(admin_requests.RequestError):
        n("sub_add", {"url": "https://a.example.com/x", "kind": "podcast", "max_per_day": 3})


def test_命令行_kind和max_per_day(data_root, net, capsys):
    from cloud.__main__ import main
    _lib(data_root)
    base = ["admin", "--data-root", str(data_root), "sub", "add"]
    tail = ["--name", "论文乙", "--source-type", "rss"]
    assert main(base + [PAPER_FEED, "--kind", "papers", "--max-per-day", "9", *tail], env={}) == 0
    assert "papers" in capsys.readouterr().out
    lib = library.locate(str(data_root))
    sub = public_subs.list_all(lib, "papers")[0]
    assert sub["max_per_day"] == 9 and sub["cloud_kind"] == "papers"
    # 只有论文能设；超范围、不认得的种类都拒
    assert main(base + [MEET_FEED, "--kind", "meetings", "--max-per-day", "3", *tail], env={}) == 1
    assert main(base + [MEET_FEED + "/2", "--kind", "papers", "--max-per-day", "31", *tail], env={}) == 1
    assert main(base + [MEET_FEED + "/3", "--kind", "meeting", *tail], env={}) == 1
    capsys.readouterr()
    assert main(base + [MEET_FEED, "--kind", "meetings", "--name", "会议乙", "--source-type", "rss"], env={}) == 0
    assert "YouTube" in capsys.readouterr().out   # 会议的提醒


def test_命令行帮助写了会议和论文(capsys):
    from cloud.__main__ import main
    with pytest.raises(SystemExit):
        main(["admin", "sub", "add", "--help"])
    out = capsys.readouterr().out
    assert "meetings" in out and "会议" in out and "papers" in out and "论文" in out and "--max-per-day" in out


def test_管理后台的种类下拉有会议和论文():
    html = (ROOT / "cloud" / "console" / "templates" / "subscriptions.html").read_text(encoding="utf-8")
    assert 'value="meetings"' in html and ">会议<" in html and 'value="papers"' in html and ">论文<" in html


# ---------------------------------------------------------------- 目录

def test_目录的kind取cloud_kind_jobs的kind仍是处理方式(data_root, net, monkeypatch):
    lib = _lib(data_root)
    m = public_subs.add(lib, url=MEET_FEED, name="会议甲", kind="meetings", source_type="rss")
    p = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    t = public_subs.add(lib, url=FEED_URL, name="信息甲", kind="track", source_type="rss")
    conn = db.open_db(str(data_root))
    try:
        service.create_account(conn, EMAIL_A, PW)
        catalog.reconcile(conn, str(data_root))
        assert catalog.get(conn, m["id"])["kind"] == "meetings"
        assert catalog.get(conn, p["id"])["kind"] == "papers"
        assert catalog.get(conn, t["id"])["kind"] == "track"
    finally:
        conn.close()
    c = Client(api_app.create_app(str(data_root), "spark.example.com"))
    tok = c.token(EMAIL_A)
    kinds = {s["id"]: s["kind"] for s in c.json("GET", "/api/v1/catalog", tok)["subscriptions"]}
    assert kinds == {m["id"]: "meetings", p["id"]: "papers", t["id"]: "track"}
    # 任务表里的 kind 只有 podcast、track（CHECK 约束）
    w = make_worker(data_root)
    net.feeds[MEET_FEED] = _rss("会议", [])
    net.feeds[PAPER_FEED] = _rss("论文", [])
    net.feeds[FEED_URL] = _rss("信息", [])
    install_guards(monkeypatch)
    w.run_once()
    conn = db.open_db(str(data_root))
    try:
        assert {r["kind"] for r in jobs.recent(conn, 50)} <= {"podcast", "track"}
    finally:
        conn.close()


# ---------------------------------------------------------------- 会议

def test_会议订阅_输出在会议文件夹_content_type是summit(data_root, net, monkeypatch):
    net.feeds[MEET_FEED] = _rss("测试会议", [{"title": f"演讲{i}", "link": f"https://meet.example.com/t/{i}",
                                             "date": formatdate(BASE - i * 86400, usegmt=True)} for i in (1, 2)])
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=MEET_FEED, name="测试会议", kind="meetings", source_type="rss")
    g = install_guards(monkeypatch)
    rows = make_worker(data_root).run_once()
    assert g.hits == [] and g.spawned == []
    assert rows[0]["status"] == "ok" and rows[0]["kind"] == "podcast", rows
    assert sub["folder"] == os.path.join(lib.spark_dir, "会议", "测试会议")
    m = core_manifest.load(sub["folder"])
    assert m.get("content_type") == "summit"
    assert sum(1 for r in m["entries"].values() if r.get("ok")) == 2
    assert not os.path.exists(os.path.join(lib.spark_dir, "播客", "测试会议"))


# ---------------------------------------------------------------- 论文

def _run_papers(data_root, sub, monkeypatch, day, calls, max_items=20):
    monkeypatch.setattr(papers_run, "today", lambda: day)
    monkeypatch.setattr(seam, "_PAPER_FETCH", _fake_fetch(calls))
    lib = library.locate(str(data_root))
    sub = public_subs.get(lib, sub["id"])
    return seam.process(lib, sub, make_policy(), max_items=max_items)


def test_论文订阅_12篇只处理最新5篇_第二天3篇新的只处理这3篇(data_root, net, monkeypatch):
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 12))
    g = install_guards(monkeypatch)
    calls: list = []

    got = seam.check(lib, sub)
    assert got["error"] is None and got["total"] == 12 and got["new_count"] == 5

    # 先换今天，再查
    monkeypatch.setattr(papers_run, "today", lambda: "2026-12-01")
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-01", calls)
    assert (res["found"], res["selected"], res["processed"], res["failed"]) == (12, 5, 5, 0), res
    assert sorted(calls) == sorted(f"https://arxiv.org/abs/2601.{i:05d}" for i in range(8, 13))
    folder = sub["folder"]
    assert folder == os.path.join(lib.spark_dir, "论文", "论文甲")
    mds = sorted(f for f in os.listdir(folder) if f.endswith(".md"))
    assert len(mds) == 5
    pdfs = os.listdir(os.path.join(folder, "attachments"))
    assert len(pdfs) == 5 and all(f.endswith(".pdf") for f in pdfs)
    text = open(os.path.join(folder, mds[0]), encoding="utf-8").read()
    assert "pdf: " in text and "arxiv: " in text and "## 正文" in text
    # 同一天再来：名额用完，没有新的
    assert seam.check(lib, public_subs.get(lib, sub["id"]))["new_count"] == 0
    # 旧的 7 篇记成跳过，不补
    rows = core_manifest.load(folder)["entries"]
    assert sum(1 for r in rows.values() if r.get("ok")) == 5
    assert sum(1 for r in rows.values() if r.get("no_content")) == 7

    # 第二天：源里多了 3 篇更新的
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 15))
    calls.clear()
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-02", calls)
    assert (res["found"], res["processed"]) == (3, 3), res
    assert sorted(calls) == sorted(f"https://arxiv.org/abs/2601.{i:05d}" for i in (13, 14, 15))
    assert len([f for f in os.listdir(folder) if f.endswith(".md")]) == 8
    # 第三天没有新的：什么也不做
    calls.clear()
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-03", calls)
    assert res["selected"] == 0 and calls == []
    assert g.hits == [] and g.spawned == []
    # 只往公共库里的这个订阅文件夹写，没有写进个人版的 论文/ 以外的地方
    assert not os.path.exists(os.path.join(lib.spark_dir, "信息", "论文甲"))


def test_论文订阅_每天名额按max_per_day_一次最多max_items(data_root, net, monkeypatch):
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=PAPER_FEED, name="论文乙", kind="papers", source_type="rss", max_per_day=3)
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 10))
    install_guards(monkeypatch)
    calls: list = []
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-01", calls, max_items=2)
    assert res["processed"] == 2
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-01", calls, max_items=2)
    assert res["processed"] == 1                   # 名额只剩 1
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-02", calls, max_items=2)
    assert res["processed"] == 0 and len(calls) == 3   # 余下的已记成跳过，第二天不补


def test_论文订阅_一篇失败不影响别的_失败的下次再试(data_root, net, monkeypatch):
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=PAPER_FEED, name="论文丙", kind="papers", source_type="rss")
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 2))
    install_guards(monkeypatch)
    good = _fake_fetch([])

    def flaky(url):
        if url.endswith("00002"):
            raise RuntimeError("打不开这个链接")
        return good(url)

    monkeypatch.setattr(papers_run, "today", lambda: "2026-12-01")
    monkeypatch.setattr(seam, "_PAPER_FETCH", flaky)
    res = seam.process(lib, public_subs.get(lib, sub["id"]), make_policy(), max_items=5)
    assert (res["processed"], res["failed"]) == (1, 1) and "打不开" in res["errors"][0]
    monkeypatch.setattr(papers_run, "today", lambda: "2026-12-02")
    monkeypatch.setattr(seam, "_PAPER_FETCH", good)
    res = seam.process(lib, public_subs.get(lib, sub["id"]), make_policy(), max_items=5)
    assert (res["processed"], res["failed"]) == (1, 0)


# ---------------------------------------------------------------- 个人版不变

def test_个人版core_papers_输出路径不变(tmp_path):
    root = str(tmp_path)
    assert clips.PAPERS_DIR == "Spark/论文"
    art, data, _ = _fake_fetch([])("https://arxiv.org/abs/2601.00001")
    papers._write_pdf(root, art["pdf"], data)   # 不传 folder：照旧是 Spark/论文/attachments/
    assert (tmp_path / "Spark" / "论文" / art["pdf"]).read_bytes() == data
    assert papers.find_existing(root, aid="2601.00001") is None
    (tmp_path / "Spark" / "论文" / "20251101_a.md").write_text(
        '---\ntitle: "a"\nurl: "https://arxiv.org/abs/2601.00001"\narxiv: "2601.00001"\n---\n# a\n', encoding="utf-8")
    assert papers.find_existing(root, aid="2601.00001")["path"] == "Spark/论文/20251101_a.md"
    # 指定文件夹：只看那个文件夹
    assert papers.find_existing(root, aid="2601.00001", folder="Spark/论文/订阅") is None


# ---------------------------------------------------------------- /latest 和 /public/file

def test_latest_种类是meeting和paper_pdf按attachment下发(data_root, net, monkeypatch):
    lib = _lib(data_root)
    meet = public_subs.add(lib, url=MEET_FEED, name="会议甲", kind="meetings", source_type="rss")
    paper = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 2))
    install_guards(monkeypatch)
    _run_papers(data_root, paper, monkeypatch, "2026-12-01", [])
    # 会议：直接放一条处理记录和文件（会议的处理线已在上面的用例里跑过）
    mf = pathlib.Path(meet["folder"])
    (mf / "speech").mkdir(parents=True)
    (mf / "speech" / "001_演讲.md").write_text("# 演讲\n", encoding="utf-8")
    (mf / ".manifest.json").write_text(json.dumps({"content_type": "summit", "entries": {
        "m1": {"rank": 1, "ok": True, "entry": {"id": "m1", "title": "演讲", "publish_date": "20251101"},
               "speech_relative_path": "speech/001_演讲.md"}}}), encoding="utf-8")
    conn = db.open_db(str(data_root))
    try:
        acct = service.create_account(conn, EMAIL_A, PW)
        catalog.reconcile(conn, str(data_root))
        aid = acct.id if hasattr(acct, "id") else acct["id"] if isinstance(acct, dict) else acct
        follows.follow(conn, aid, meet["id"])
        follows.follow(conn, aid, paper["id"])
    finally:
        conn.close()
    c = Client(api_app.create_app(str(data_root), "spark.example.com"))
    tok = c.token(EMAIL_A)
    items = c.json("GET", "/api/v1/latest", tok)["items"]
    by_sub = {}
    for it in items:
        by_sub.setdefault(it["sub_id"], set()).add(it["kind"])
    assert by_sub == {meet["id"]: {"meeting"}, paper["id"]: {"paper"}}
    # PDF 原件
    pdf = next(f for f in os.listdir(os.path.join(paper["folder"], "attachments")))
    rel = f"Spark/论文/论文甲/attachments/{pdf}"
    r = c.call("GET", "/api/v1/public/file", token=tok, query={"path": rel})
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/pdf"
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert "Content-Security-Policy" in r.headers


# ---------------------------------------------------------------- 审查后补的几条

def test_同名播客不会写进会议文件夹_反向也一样(data_root):
    lib = _lib(data_root)
    m = public_subs.add(lib, url=MEET_FEED, name="GTC", kind="meetings", source_type="rss")
    os.makedirs(m["folder"], exist_ok=True)
    open(os.path.join(m["folder"], ".manifest.json"), "w").write('{"entries": {}, "content_type": "summit"}')
    p = public_subs.add(lib, url=MEET_FEED + "/p", name="GTC", kind="podcast", source_type="rss")
    assert m["folder"] == os.path.join(lib.spark_dir, "会议", "GTC")
    assert p["folder"] == os.path.join(lib.spark_dir, "播客", "GTC") and p["folder"] != m["folder"]
    # 反向：先有播客，再加同名会议
    q = public_subs.add(lib, url=MEET_FEED + "/q", name="Foo", kind="podcast", source_type="rss")
    os.makedirs(q["folder"], exist_ok=True)
    open(os.path.join(q["folder"], ".manifest.json"), "w").write('{"entries": {}, "content_type": "series"}')
    r = public_subs.add(lib, url=MEET_FEED + "/r", name="Foo", kind="meetings", source_type="rss")
    assert r["folder"] == os.path.join(lib.spark_dir, "会议", "Foo") and r["folder"] != q["folder"]


def test_拿掉论文订阅后再加同名_不沿用旧文件夹(data_root):
    lib = _lib(data_root)
    a = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    os.makedirs(a["folder"])
    assert public_subs.remove(lib, a["id"])
    b = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    assert b["folder"] != a["folder"] and b["folder"].startswith(os.path.join(lib.spark_dir, "论文") + os.sep)


@pytest.mark.parametrize("host", ["10.0.0.1", "192.168.1.5", "169.254.169.254"])
def test_论文链接指向内网_不抓(data_root, net, monkeypatch, host):
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    net.feeds[PAPER_FEED] = _rss("论文源", [{"title": "内网", "link": f"http://{host}/x.pdf",
                                          "date": formatdate(BASE, usegmt=True)}])
    install_guards(monkeypatch)
    calls: list = []
    res = _run_papers(data_root, sub, monkeypatch, "2026-12-01", calls)
    assert calls == [] and res["processed"] == 0 and res["failed"] == 1 and "不能抓取" in res["errors"][0]
    rows = core_manifest.load(sub["folder"])["entries"]
    assert [r.get("no_content") for r in rows.values()] == [True]
    assert not [r for r in net.requests if host in r[1]]


def test_一直失败的链接_一天只试一次_累计3次后不再试_不挤掉新论文(data_root, net, monkeypatch):
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss", max_per_day=2)
    items = _paper_items(1, 1)
    net.feeds[PAPER_FEED] = _rss("论文源", items)
    install_guards(monkeypatch)
    good = _fake_fetch([])
    tried: list = []

    def fetch(url):
        tried.append(url)
        if url.endswith("00001"):
            raise RuntimeError("永远打不开")
        return good(url)

    monkeypatch.setattr(seam, "_PAPER_FETCH", fetch)

    def go(day):
        monkeypatch.setattr(papers_run, "today", lambda: day)
        return seam.process(lib, public_subs.get(lib, sub["id"]), make_policy(), max_items=5)

    assert go("2026-12-01")["failed"] == 1
    assert go("2026-12-01")["selected"] == 0            # 同一天不再试
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 3))   # 新来两篇
    res = go("2026-12-02")
    assert res["processed"] == 2 and res["failed"] == 0 and res["selected"] == 2   # 新的先做，旧的没占名额
    res = go("2026-12-03")
    assert res["failed"] == 1                           # 第 2 次失败
    res = go("2026-12-04")
    assert res["failed"] == 1                           # 第 3 次失败，记成 no_content
    n = len(tried)
    assert go("2026-12-05")["selected"] == 0 and len(tried) == n
    row = core_manifest.load(sub["folder"])["entries"]
    assert [r for r in row.values() if r.get("no_content")]


def test_同一篇出现在两个订阅_只处理一次_第二个不占名额(data_root, net, monkeypatch):
    lib = _lib(data_root)
    a = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss", max_per_day=2)
    b = public_subs.add(lib, url=PAPER_FEED + "/b", name="论文乙", kind="papers", source_type="rss", max_per_day=2)
    net.feeds[PAPER_FEED] = _rss("甲", _paper_items(3, 3))
    net.feeds[PAPER_FEED + "/b"] = _rss("乙", _paper_items(1, 3))   # 最新的第 3 篇重复
    install_guards(monkeypatch)
    calls: list = []
    _run_papers(data_root, a, monkeypatch, "2026-12-01", calls)
    assert len(calls) == 1
    res = _run_papers(data_root, b, monkeypatch, "2026-12-01", calls)
    assert res["processed"] == 2 and len(calls) == 3           # 重复的没抓，且没占 2 个名额
    assert calls.count("https://arxiv.org/abs/2601.00003") == 1
    rows = core_manifest.load(b["folder"])["entries"]
    assert any(r.get("ok") and not r.get("relative_path") for r in rows.values())


def test_论文处理记录不写content_type(data_root, net, monkeypatch):
    lib = _lib(data_root)
    sub = public_subs.add(lib, url=PAPER_FEED, name="论文甲", kind="papers", source_type="rss")
    net.feeds[PAPER_FEED] = _rss("论文源", _paper_items(1, 1))
    install_guards(monkeypatch)
    _run_papers(data_root, sub, monkeypatch, "2026-12-01", [])
    assert "content_type" not in core_manifest.load(sub["folder"])
