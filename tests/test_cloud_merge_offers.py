"""Spark Cloud v0.6 批 6c：合并询问（docs/云端规格/v0.6-内容流转.md 第五节）。

核对：建议批准并上线后，私订同一个源（写法不同也算）的人各得一条询问，别的源、别的种类、已停用的、提建议者自己的不问；
同意 = 关注公共订阅 + 停用私人订阅，私有文件和星标一个字节不动；不同意什么都不动；30 天不回答记 expired；
询问只有本人看得到、答得了；重跑不重复；同意后满 30 天清钥匙。不联网，数据在 tmp_path。
"""

from __future__ import annotations

import pytest

from cloud import db
from cloud.accounts import follows, merge_offers, service, suggestions
from cloud.private import report_jobs
from cloud.public import admin_requests, catalog
from tests.test_cloud_api_catalog import PW
from tests.test_cloud_processing import add_sub
from tests.test_cloud_suggestions import (A, ADMIN, B, FEED, _api, _conn, _feed, _id, _key, _row, root)  # noqa: F401

C, D = "c@example.com", "d@example.com"
LIKE_FEED = "HTTPS://Feeds.Example.com:443/show.xml/"       # 同一个源的另一种写法
OTHER = "https://feeds.example.com/other.xml"


@pytest.fixture
def world(root, tmp_path, monkeypatch):
    _key(tmp_path, monkeypatch)
    cipher = report_jobs.load_cipher()
    conn = _conn(root)
    for email in (C, D):
        service.create_account(conn, email, PW)
    conn.close()
    return root, cipher


def _online(root, cipher):
    """A 从自己的私人订阅提建议 → 批准 → sub_add 做完 → 公共订阅上线并进目录。返回公共订阅 id。"""
    fid = _feed(root, A, cipher=cipher)
    a_id, admin_id = _id(root, A), _id(root, ADMIN)
    conn = _conn(root)
    sid = suggestions.create(conn, a_id, kind="podcast", url=FEED, title="某播客", from_feed_id=fid)["id"]
    suggestions.set_probe(conn, sid, True, "ok")
    with db.transaction(conn):
        req = admin_requests.submit(conn, "sub_add", {"url": FEED, "kind": "podcast", "name": "某播客"}, admin_id,
                                    in_transaction=True)
        suggestions.approve(conn, sid, admin_id, req)
    conn.execute("UPDATE admin_requests SET status = 'done' WHERE id = ?", (req,))
    conn.close()
    sub = add_sub(root, FEED, "某播客", "podcast")
    conn = _conn(root)
    catalog.reconcile(conn, str(root))
    conn.close()
    return sub["id"], sid


def _items(root):
    from cloud.public import subscriptions as public_subs
    from cloud.public.library import locate
    return public_subs.list_all(locate(str(root)))


def _offers(root):
    conn = _conn(root)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM merge_offers ORDER BY created_at, rowid")]
    finally:
        conn.close()


def test_扫描_同源各一条_别的源_别的种类_已停用_提建议者不问(world):
    root, cipher = world
    b = _feed(root, B, url=LIKE_FEED, cipher=cipher)
    c = _feed(root, C, url=OTHER, cipher=cipher)
    d = _feed(root, D, cipher=cipher)
    conn = _conn(root)
    conn.execute("UPDATE private_feeds SET enabled = 0 WHERE id = ?", (d,))       # D 已停用
    conn.close()
    sub_id, sid = _online(root, cipher)
    conn = _conn(root)
    assert merge_offers.scan(conn, cipher, _items(root), now=1000) == 1
    assert merge_offers.scan(conn, cipher, _items(root), now=1001) == 0               # 扫过不再扫
    assert _row(root, sid)["offers_scanned"] == 1
    conn.close()
    offers = _offers(root)
    assert [(o["account_id"], o["feed_id"], o["sub_id"], o["status"]) for o in offers] == [(_id(root, B), b, sub_id, "asked")]
    assert offers[0]["expires_at"] == 1000 + merge_offers.OFFER_DAYS and c and offers[0]["title"] == "某播客"


def test_扫描_公共订阅还没进目录_留到下一轮(world):
    root, cipher = world
    _feed(root, B, cipher=cipher)
    sub_id, sid = _online(root, cipher)
    conn = _conn(root)
    conn.execute("UPDATE public_catalog SET status = 'removed' WHERE sub_id = ?", (sub_id,))
    assert merge_offers.scan(conn, cipher, _items(root)) == 0
    assert _row(root, sid)["offers_scanned"] == 0
    conn.execute("UPDATE public_catalog SET status = 'active' WHERE sub_id = ?", (sub_id,))
    assert merge_offers.scan(conn, cipher, _items(root)) == 1
    conn.close()


def test_同意_关注公共订阅_停用私人订阅_私有文件和星标不动_重复调不变(world):
    root, cipher = world
    b = _feed(root, B, cipher=cipher)
    conn = _conn(root)
    conn.execute("INSERT INTO reading_flags (account_id, flag, scope, path, title, added_at) VALUES (?, 'starred', 'private', 'Spark/播客/a.md', 'a', 1)",
                 (_id(root, B),))
    conn.close()
    sub_id, _ = _online(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root), now=1000)
    oid = merge_offers.list_for_account(conn, _id(root, B))[0]["id"]
    before_cfg = conn.execute("SELECT config FROM private_feeds WHERE id = ?", (b,)).fetchone()[0]
    assert merge_offers.answer(conn, _id(root, B), oid, True, now=2000)["status"] == "accepted"
    assert sub_id in follows.following(conn, _id(root, B))
    row = conn.execute("SELECT enabled, config FROM private_feeds WHERE id = ?", (b,)).fetchone()
    assert (row["enabled"], row["config"]) == (0, before_cfg)                     # 只停用，配置没动
    assert [tuple(r) for r in conn.execute("SELECT scope, path FROM reading_flags")] == [("private", "Spark/播客/a.md")]
    assert merge_offers.apply_accepted(conn) == 0 and merge_offers.list_for_account(conn, _id(root, B)) == []
    with pytest.raises(merge_offers.NotAsked):
        merge_offers.answer(conn, _id(root, B), oid, True)
    conn.close()
    assert _offers(root)[0]["applied_at"] == 2000


def test_不同意_什么都不动_过期按不同意_过期后答不了(world):
    root, cipher = world
    b = _feed(root, B, cipher=cipher)
    c = _feed(root, C, cipher=cipher)
    sub_id, _ = _online(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root), now=1000)
    ob = merge_offers.list_for_account(conn, _id(root, B))[0]["id"]
    oc = merge_offers.list_for_account(conn, _id(root, C))[0]["id"]
    assert merge_offers.answer(conn, _id(root, B), ob, False, now=1500)["status"] == "declined"
    assert follows.following(conn, _id(root, B)) == []
    assert conn.execute("SELECT enabled FROM private_feeds WHERE id = ?", (b,)).fetchone()[0] == 1
    with pytest.raises(merge_offers.NotAsked):
        merge_offers.answer(conn, _id(root, C), oc, True, now=1000 + merge_offers.OFFER_DAYS)   # 到点了答不了
    assert merge_offers.housekeeping(conn, now=1000 + merge_offers.OFFER_DAYS)["expired"] == 1
    assert conn.execute("SELECT status FROM merge_offers WHERE id = ?", (oc,)).fetchone()[0] == "expired"
    assert conn.execute("SELECT enabled FROM private_feeds WHERE id = ?", (c,)).fetchone()[0] == 1
    assert sub_id and merge_offers.list_for_account(conn, _id(root, C)) == []
    conn.close()


def test_同意时公共订阅已被拿掉_记expired写原因_私人订阅照旧(world):
    root, cipher = world
    b = _feed(root, B, cipher=cipher)
    sub_id, _ = _online(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root), now=1000)
    oid = merge_offers.list_for_account(conn, _id(root, B))[0]["id"]
    conn.execute("UPDATE public_catalog SET status = 'removed' WHERE sub_id = ?", (sub_id,))
    merge_offers.answer(conn, _id(root, B), oid, True, now=2000)
    row = conn.execute("SELECT status, detail, applied_at FROM merge_offers WHERE id = ?", (oid,)).fetchone()
    assert row["status"] == "expired" and "不在目录" in row["detail"] and row["applied_at"] is None
    assert conn.execute("SELECT enabled FROM private_feeds WHERE id = ?", (b,)).fetchone()[0] == 1
    conn.close()


def test_同意后满30天_还停着就清钥匙_自己又启用的不清(world):
    root, cipher = world
    b, c = _feed(root, B, cipher=cipher), _feed(root, C, cipher=cipher)
    _online(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root), now=1000)
    for who in (B, C):
        oid = merge_offers.list_for_account(conn, _id(root, who))[0]["id"]
        merge_offers.answer(conn, _id(root, who), oid, True, now=2000)
    conn.execute("UPDATE private_feeds SET enabled = 1 WHERE id = ?", (c,))          # C 自己又启用了
    assert merge_offers.housekeeping(conn, now=2000 + merge_offers.RETENTION - 1)["purged"] == 0
    assert merge_offers.housekeeping(conn, now=2000 + merge_offers.RETENTION)["purged"] == 1
    assert conn.execute("SELECT length(config) FROM private_feeds WHERE id = ?", (b,)).fetchone()[0] == 0
    assert conn.execute("SELECT length(config) FROM private_feeds WHERE id = ?", (c,)).fetchone()[0] > 0
    conn.close()


def test_接口_只看得到自己的_别人答不了_404_答两次409(world):
    root, cipher = world
    _feed(root, B, cipher=cipher)
    _feed(root, C, cipher=cipher)
    _online(root, cipher)
    conn = _conn(root)
    merge_offers.scan(conn, cipher, _items(root))
    conn.close()
    c, t = _api(root)
    t["B"], t["C"] = c.token(B), c.token(C)
    mine = c.json("GET", "/api/v1/merge-offers", t["B"])["items"]
    assert len(mine) == 1 and set(mine[0]) == {"id", "title", "status", "detail", "created_at", "expires_at"}
    oid = mine[0]["id"]
    assert c.json("GET", "/api/v1/merge-offers", t["A"])["items"] == []
    assert c.call("POST", f"/api/v1/merge-offers/{oid}", token=t["C"], body={"accept": True}).status_code == 404
    assert c.call("POST", "/api/v1/merge-offers/" + "z" * 65, token=t["B"], body={"accept": True}).status_code == 404
    assert c.call("POST", f"/api/v1/merge-offers/{oid}", token=t["B"], body={"accept": "yes"}).status_code == 400
    assert c.call("POST", f"/api/v1/merge-offers/{oid}", token=t["B"], body={"accept": True}).status_code == 200
    assert c.call("POST", f"/api/v1/merge-offers/{oid}", token=t["B"], body={"accept": False}).status_code == 409
    assert c.json("GET", "/api/v1/merge-offers", t["B"])["items"] == []
    assert len(c.json("GET", "/api/v1/merge-offers", t["C"])["items"]) == 1                # C 的没被动
