"""订阅建议整条链的端到端用例（v0.6 批 6a→6b→6c，2026-12-12 本机走查补）。

走查时后台批准要探测公网，本机走不通。这里只换「主机名解析」和「读订阅源」两个外部接口，
生产代码里的内网保护（cloud/worker/urlguard.check）原样在跑：测试会核对它真的查过解析。

链：用户 A 在接口提建议 → worker 探测（过 urlguard）→ 管理员在后台批准 → worker 执行 sub_add（过 urlguard）
→ 目录对账 → 合并询问扫描 → 私订同一个源的 B 回答（同意 / 保持私人）。
"""

from __future__ import annotations

import pytest

from cloud.accounts import follows, merge_offers, service
from cloud.private import report_jobs
from cloud.public import catalog
from cloud.worker import requests as admin_work
from cloud.worker import urlguard
from tests.test_cloud_api_catalog import PW
from tests.test_cloud_processing import make_worker
from tests.test_cloud_suggestions import (A, B, FEED, _admin, _api, _body, _conn, _feed, _id, _key, _row, root)  # noqa: F401
from tests.test_cloud_worker_requests import Resolver

SAME_SOURCE = "HTTPS://Feeds.Example.com:443/show.xml/"     # B 私订的同一个源，写法不同


class _FakeSeam:
    """读订阅源的替身：只在测试里换，不碰解析和内网判断。"""

    @staticmethod
    def discover(url):
        return {"name": "某播客", "source_type": "rss", "count": 7}


@pytest.fixture
def chain(root, tmp_path, monkeypatch):
    _key(tmp_path, monkeypatch)
    cipher = report_jobs.load_cipher()
    resolver = Resolver()
    original_check = urlguard.check
    monkeypatch.setattr(urlguard, "resolve", resolver)         # 只换解析
    monkeypatch.setattr(admin_work, "_seam", lambda: _FakeSeam)
    assert urlguard.check is original_check                     # 内网保护本身没动
    return root, cipher, resolver


def _run_chain(root, cipher):
    """A 提建议 … 目录对账。返回 (建议 id, B 的私人订阅 id, 公共订阅 id)。"""
    b_feed = _feed(root, B, url=SAME_SOURCE, cipher=cipher)
    c, tok = _api(root)
    r = c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body())
    assert r.status_code == 201
    sid = r.get_json()["id"]
    worker = make_worker(root)
    conn = _conn(root)
    assert admin_work.run_probes(worker, conn) == 1
    assert _row(root, sid)["probe_status"] == "ok"
    conn.close()
    browser = _admin(root)
    assert browser.post("/suggestions/approve", data={"csrf": browser.csrf, "id": sid}).status_code == 303
    assert _row(root, sid)["status"] == "approved"
    conn = _conn(root)
    done = admin_work.run_pending(worker, conn)
    assert [(q["action"], q["status"]) for q in done] == [("sub_add", "done")]
    catalog.reconcile(conn, str(root))
    sub_id = conn.execute("SELECT sub_id FROM public_catalog WHERE status = 'active' ORDER BY rowid DESC").fetchone()[0]
    conn.close()
    return sid, b_feed, sub_id


def _items(root):
    from cloud.public import subscriptions as public_subs
    from cloud.public.library import locate
    return public_subs.list_all(locate(str(root)))


def test_全链_探测和sub_add都过了内网保护_合并询问只发给同源私订的人(chain):
    root, cipher, resolver = chain
    sid, b_feed, sub_id = _run_chain(root, cipher)
    assert "feeds.example.com" in {h for h, _ in resolver.calls}         # 探测和 sub_add 都真的查过解析
    conn = _conn(root)
    assert merge_offers.scan(conn, cipher, _items(root)) == 1
    offers = merge_offers.list_for_account(conn, _id(root, B))
    assert [o["title"] for o in offers] == ["某播客"]
    assert merge_offers.list_for_account(conn, _id(root, A)) == []       # 提建议的人不被问
    assert _row(root, sid)["offers_scanned"] == 1
    conn.close()


def test_全链_内网地址过不了_探测失败_批准不了(chain, root):
    root, cipher, resolver = chain
    resolver.answers["feeds.example.com"] = ["10.0.0.5"]                 # 同一个名字解析成内网
    c, tok = _api(root)
    sid = c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body()).get_json()["id"]
    conn = _conn(root)
    admin_work.run_probes(make_worker(root), conn)
    conn.close()
    assert _row(root, sid)["probe_status"] == "failed"
    browser = _admin(root)
    assert browser.post("/suggestions/approve", data={"csrf": browser.csrf, "id": sid}).status_code == 409
    assert _row(root, sid)["status"] == "pending"


def test_全链_同意合并_关注公共订阅_私人订阅停用(chain):
    root, cipher, _ = chain
    _, b_feed, sub_id = _run_chain(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root))
    oid = merge_offers.list_for_account(conn, _id(root, B))[0]["id"]
    assert merge_offers.answer(conn, _id(root, B), oid, True)["status"] == "accepted"
    assert sub_id in follows.following(conn, _id(root, B))
    assert conn.execute("SELECT enabled FROM private_feeds WHERE id = ?", (b_feed,)).fetchone()[0] == 0
    conn.close()


def test_全链_保持私人_什么都不动_询问不再出现(chain):
    root, cipher, _ = chain
    _, b_feed, sub_id = _run_chain(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root))
    before = dict(conn.execute("SELECT enabled, config FROM private_feeds WHERE id = ?", (b_feed,)).fetchone())
    oid = merge_offers.list_for_account(conn, _id(root, B))[0]["id"]
    assert merge_offers.answer(conn, _id(root, B), oid, False)["status"] == "declined"
    assert sub_id not in follows.following(conn, _id(root, B))
    assert dict(conn.execute("SELECT enabled, config FROM private_feeds WHERE id = ?", (b_feed,)).fetchone()) == before
    assert merge_offers.list_for_account(conn, _id(root, B)) == []
    assert merge_offers.scan(conn, cipher, _items(root)) == 0           # 扫过不再问
    assert merge_offers.apply_accepted(conn) == 0
    conn.close()
