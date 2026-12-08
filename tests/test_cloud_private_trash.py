"""Spark Cloud v0.4 第 3 批：私有区回收区（docs/云端规格/v0.4-私有区上传和回收区.md 第 2 节、第 4 节「回收区」）。

核对：
- GET /private/trash 列出删掉的 .md 和图片，path、name、size、deleted_at、expires_at、restorable 对。
- 恢复：回到原路径，sha 不变，格子和空的日期目录去掉；原位置有文件 409 exists，两边都不动；
  只差大小写 409 name_conflict；路径上有文件 409 path_conflict；父文件夹没了就新建（含 12 层）；条目数上限 413。
- .origin 坏了、缺了：restorable false、path null，恢复 409 not_restorable，彻底删除照常。
- id 写法：只认 <8 位数字>-<6 位数字>-<16 位小写十六进制>；别的、别人的一律 404。
- 彻底删除：用量减少，审计 private.trash_purged 只记原路径和大小。
- 自动清理：30 天边界前后各一个，只清过期的；审计 private.trash_expired；每个账号的过时临时文件也清；
  worker 一天只做一次。
- 符号链接：格子、日期目录是符号链接的不认；格子里的文件是符号链接的不能恢复。
- 访问日志里没有文件名。

数据根目录、数据库都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import passwords  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.private import files, trash, vaults  # noqa: E402
from cloud.worker import private_trash, scheduler  # noqa: E402
from tests.test_cloud_api_private import (DOMAIN, EMAIL_A, EMAIL_B, Client, account_id,  # noqa: E402
                                          make_data_root, snapshot)
from tests.test_cloud_processing import install_guards  # noqa: E402

TRASH = "/api/v1/private/trash"
NOTE = "Spark/笔记/第一篇.md"
IMG = "Spark/笔记/图/一张.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 30
DAY = 86400


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    g = install_guards(monkeypatch)
    yield g
    assert g.hits == [] and g.spawned == [], (g.hits, g.spawned)


def _new_world(tmp_path, **limits):
    data = make_data_root(tmp_path, [(EMAIL_A, "user"), (EMAIL_B, "user")])
    app = api_app.create_app(str(data), DOMAIN, private_limits=files.Limits(**limits) if limits else None)
    c = Client(app)
    w = {"data": data, "app": app, "c": c, "ta": c.token(EMAIL_A), "tb": c.token(EMAIL_B),
         "a": account_id(data, EMAIL_A), "b": account_id(data, EMAIL_B)}
    c.tree(w["ta"])
    c.tree(w["tb"])
    return w


@pytest.fixture
def world(tmp_path):
    return _new_world(tmp_path)


def _err(r):
    return r.get_json()["error"]["code"]


def _user(w, who="a") -> pathlib.Path:
    return w["data"] / vaults.USERS_DIR / w[who]


def _put(w, path, body, who="a"):
    r = w["c"].put(w["t" + who], path, body)
    assert r.status_code == 201, r.get_data(as_text=True)[:200]
    return r.get_json()["sha"]


def _del(w, path, sha, who="a"):
    r = w["c"].delete(w["t" + who], path, sha)
    assert r.status_code == 200, r.get_data(as_text=True)[:200]


def _list(w, who="a"):
    r = w["c"].call("GET", TRASH, token=w["t" + who])
    assert r.status_code == 200, r.get_data(as_text=True)[:200]
    return r.get_json()


def _restore(w, tid, who="a"):
    return w["c"].call("POST", f"{TRASH}/{tid}/restore", token=w["t" + who])


def _purge(w, tid, who="a"):
    return w["c"].call("DELETE", f"{TRASH}/{tid}", token=w["t" + who])


def _usage(w, who="a"):
    return w["c"].call("GET", "/api/v1/private/usage", token=w["t" + who]).get_json()


def _audit(w, action):
    conn = db.open_db(str(w["data"]))
    try:
        return [dict(r) for r in conn.execute("SELECT actor, action, target, detail FROM audit_log WHERE action = ?"
                                              " ORDER BY id", (action,))]
    finally:
        conn.close()


def _pv_cache(w, who="a"):
    pv = vaults.locate(str(w["data"]), w[who])
    return pv, w["app"].extensions["spark_private_caches"].get(w[who])


def _trash_dirs(w, who="a"):
    return sorted(p.name for p in (_user(w, who) / vaults.TRASH_DIR).iterdir())


def _only_slot(w, who="a") -> pathlib.Path:
    days = list((_user(w, who) / vaults.TRASH_DIR).iterdir())
    assert len(days) == 1
    slots = list(days[0].iterdir())
    assert len(slots) == 1
    return slots[0]


# ---------------------------------------------------------------- 列出

def test_删一个md一张图片_列出两条_path正确(world):
    w = world
    sha_n = _put(w, NOTE, "正文")
    sha_i = _put(w, IMG, PNG)
    t0 = int(time.time())
    _del(w, NOTE, sha_n)
    _del(w, IMG, sha_i)
    out = _list(w)
    assert out["count"] == 2 and out["retention_days"] == 30 and "truncated" not in out
    by_path = {i["path"]: i for i in out["items"]}
    assert set(by_path) == {NOTE, IMG}
    n = by_path[NOTE]
    assert n["name"] == "第一篇.md" and n["size"] == len("正文".encode()) and n["restorable"] is True
    assert abs(n["deleted_at"] - t0) <= 2 and n["expires_at"] == n["deleted_at"] + 30 * DAY
    assert by_path[IMG]["size"] == len(PNG)
    for i in out["items"]:
        assert trash.TRASH_ID.fullmatch(i["id"])
    # 从新到旧，同一秒按 id
    keys = [(-i["deleted_at"], i["id"]) for i in out["items"]]
    assert keys == sorted(keys)


def test_列出_空回收区_不列不合格式的东西_不跟随符号链接(world, tmp_path):
    w = world
    assert _list(w) == {"items": [], "count": 0, "retention_days": 30}
    t = _user(w) / vaults.TRASH_DIR
    (t / "不是日期").mkdir()
    (t / "2026-12-06").mkdir()
    (t / "2026-12-06" / "乱写的").mkdir()
    (t / "2026-12-06" / ".101530-0123456789abcdef").mkdir()
    outside = tmp_path / "外面"
    (outside / "101530-0123456789abcdef").mkdir(parents=True)
    (outside / "101530-0123456789abcdef" / "a.md").write_text("外面")
    os.symlink(outside, t / "2026-12-07")                                         # 日期目录是符号链接
    os.symlink(outside / "101530-0123456789abcdef", t / "2026-12-06" / "101531-0123456789abcdef")  # 格子是符号链接
    assert _list(w)["items"] == []
    for tid in ("20261207-101530-0123456789abcdef", "20261206-101531-0123456789abcdef"):
        assert _restore(w, tid).status_code == 404
        assert _purge(w, tid).status_code == 404
    assert (outside / "101530-0123456789abcdef" / "a.md").read_text() == "外面"


def test_列出_超过上限_truncated(world, monkeypatch):
    w = world
    monkeypatch.setattr(trash, "MAX_LIST", 2)
    for i in range(3):
        p = f"Spark/笔记/{i}.md"
        _del(w, p, _put(w, p, str(i)))
    out = _list(w)
    assert out["count"] == 3 and len(out["items"]) == 2 and out["truncated"] is True


# ---------------------------------------------------------------- 恢复

def test_恢复_回到原路径_sha不变_格子和日期目录去掉(world):
    w = world
    sha = _put(w, IMG, PNG)
    _del(w, IMG, sha)
    tid = _list(w)["items"][0]["id"]
    r = _restore(w, tid)
    assert r.status_code == 200
    body = r.get_json()
    assert body["path"] == IMG and body["sha"] == sha and body["size"] == len(PNG) and body["mtime_ms"] > 0
    assert w["c"].get(w["ta"], IMG).get_data() == PNG
    assert _trash_dirs(w) == []
    assert _list(w)["items"] == []
    assert _restore(w, tid).status_code == 404                     # 已经恢复过


def test_恢复_原位置有文件_409_exists_两边都不动(world):
    w = world
    sha = _put(w, NOTE, "旧的")
    _del(w, NOTE, sha)
    _put(w, NOTE, "新写的")
    tid = _list(w)["items"][0]["id"]
    before = snapshot(_user(w))
    r = _restore(w, tid)
    assert r.status_code == 409 and _err(r) == "exists"
    assert snapshot(_user(w)) == before
    assert w["c"].get(w["ta"], NOTE).get_data() == "新写的".encode()


def test_恢复_原位置是文件夹_409_exists(world):
    w = world
    sha = _put(w, "Spark/笔记/x.md", "1")
    _del(w, "Spark/笔记/x.md", sha)
    _put(w, "Spark/笔记/x.md/里面.md", "2")
    tid = _list(w)["items"][0]["id"]
    r = _restore(w, tid)
    assert r.status_code == 409 and _err(r) == "exists"


def test_恢复_只差大小写_409_name_conflict(world):
    w = world
    sha = _put(w, "Spark/笔记/Abc.md", "1")
    _del(w, "Spark/笔记/Abc.md", sha)
    _put(w, "Spark/笔记/abc.md", "2")
    tid = _list(w)["items"][0]["id"]
    before = snapshot(_user(w))
    r = _restore(w, tid)
    assert r.status_code == 409 and _err(r) == "name_conflict"
    assert snapshot(_user(w)) == before


def test_恢复_路径上有一段是文件_409_path_conflict(world):
    w = world
    sha = _put(w, "Spark/笔记/夹/a.md", "1")
    _del(w, "Spark/笔记/夹/a.md", sha)
    os.rmdir(_user(w) / vaults.VAULT_DIR / "Spark/笔记/夹")
    (_user(w) / vaults.VAULT_DIR / "Spark/笔记/夹").write_text("文件")         # 原来的文件夹位置上现在是文件
    tid = _list(w)["items"][0]["id"]
    before = snapshot(_user(w))
    r = _restore(w, tid)
    assert r.status_code == 409 and _err(r) == "path_conflict"
    assert snapshot(_user(w)) == before


def test_恢复_父文件夹没了_新建_含12层(world):
    w = world
    deep = "Spark/笔记/" + "/".join(f"d{i}" for i in range(11)) + "/深.md"
    assert len(deep.split("/")) - 2 == files.MAX_DIR_DEPTH
    sha = _put(w, deep, "深处")
    _del(w, deep, sha)
    vault = _user(w) / vaults.VAULT_DIR
    import shutil
    shutil.rmtree(vault / "Spark/笔记/d0")
    tid = _list(w)["items"][0]["id"]
    r = _restore(w, tid)
    assert r.status_code == 200 and r.get_json()["sha"] == sha
    assert (vault / deep).read_text() == "深处"
    assert (vault / "Spark/笔记/d0").stat().st_mode & 0o777 == 0o700


def test_恢复_新建文件夹超条目数上限_413_什么都不动(tmp_path):
    w0 = _new_world(tmp_path)
    sha = _put(w0, "Spark/笔记/x/y/z.md", "1")
    _del(w0, "Spark/笔记/x/y/z.md", sha)
    import shutil
    shutil.rmtree(_user(w0) / vaults.VAULT_DIR / "Spark/笔记/x")
    pv = vaults.locate(str(w0["data"]), w0["a"])
    entries = files.usage(pv, files.AccountCache(w0["a"]), fresh=True).entries     # 接口的用量有缓存，这里现算
    # 服务器按「去掉 .origin 和格子（-2），新建 x、y（+2）」算，不算日期目录。上限比现在少 1 就超
    c = Client(api_app.create_app(str(w0["data"]), DOMAIN, private_limits=files.Limits(max_entries=entries - 1)))
    ta = c.token(EMAIL_A)
    tid = c.call("GET", TRASH, token=ta).get_json()["items"][0]["id"]
    before = snapshot(_user(w0))
    r = c.call("POST", f"{TRASH}/{tid}/restore", token=ta)
    assert r.status_code == 413 and _err(r) == "too_many_entries"
    assert snapshot(_user(w0)) == before
    c = Client(api_app.create_app(str(w0["data"]), DOMAIN, private_limits=files.Limits(max_entries=entries)))
    ta = c.token(EMAIL_A)
    assert c.call("POST", f"{TRASH}/{tid}/restore", token=ta).status_code == 200


def test_总量满了_恢复和彻底删除照常(tmp_path):
    w0 = _new_world(tmp_path)
    s1 = _put(w0, "Spark/笔记/a.md", "a" * 5000)
    s2 = _put(w0, "Spark/笔记/b.md", "b" * 5000)
    _del(w0, "Spark/笔记/a.md", s1)
    _del(w0, "Spark/笔记/b.md", s2)
    used = _usage(w0)["used_bytes"]
    c = Client(api_app.create_app(str(w0["data"]), DOMAIN, private_limits=files.Limits(quota_bytes=used)))
    ta = c.token(EMAIL_A)
    r = c.put(ta, "Spark/笔记/c.md", "c")
    assert r.status_code == 413 and _err(r) == "quota_exceeded"
    items = {i["path"]: i["id"] for i in c.call("GET", TRASH, token=ta).get_json()["items"]}
    assert c.call("POST", f"{TRASH}/{items['Spark/笔记/a.md']}/restore", token=ta).status_code == 200
    assert c.call("DELETE", f"{TRASH}/{items['Spark/笔记/b.md']}", token=ta).status_code == 200


# ---------------------------------------------------------------- .origin 坏了

@pytest.mark.parametrize("how", ["坏JSON", "缺了", "路径不合规", "名字对不上", "是符号链接", "文件是符号链接"])
def test_origin坏了_不能恢复_能彻底删除(world, tmp_path, how):
    w = world
    sha = _put(w, NOTE, "正文")
    _del(w, NOTE, sha)
    slot = _only_slot(w)
    origin = slot / files.ORIGIN_FILE
    outside = tmp_path / "外面.json"
    outside.write_text(json.dumps({"path": NOTE, "size": 1}), encoding="utf-8")
    if how == "坏JSON":
        origin.write_text("{坏了", encoding="utf-8")
    elif how == "缺了":
        origin.unlink()
    elif how == "路径不合规":
        origin.write_text(json.dumps({"path": "../../别人/vault/Spark/笔记/第一篇.md"}), encoding="utf-8")
    elif how == "名字对不上":
        origin.write_text(json.dumps({"path": "Spark/笔记/别的.md"}), encoding="utf-8")
    elif how == "是符号链接":
        origin.unlink()
        os.symlink(outside, origin)
    else:
        target = tmp_path / "外面.md"
        target.write_text("外面的内容")
        (slot / "第一篇.md").unlink()
        os.symlink(target, slot / "第一篇.md")
    item = _list(w)["items"][0]
    assert item["restorable"] is False
    if how in ("坏JSON", "缺了", "路径不合规", "是符号链接"):
        assert item["path"] is None
    r = _restore(w, item["id"])
    assert r.status_code == 409 and _err(r) == "not_restorable"
    assert w["c"].get(w["ta"], NOTE).status_code == 404
    assert w["c"].get(w["ta"], "Spark/笔记/别的.md").status_code == 404
    r = _purge(w, item["id"])
    assert r.status_code == 200 and r.get_json() == {"id": item["id"], "purged": True}
    assert _trash_dirs(w) == []
    assert outside.exists()
    if how == "文件是符号链接":
        assert (tmp_path / "外面.md").read_text() == "外面的内容"


# ---------------------------------------------------------------- id 写法、隔离

def _bad_ids(good: str) -> list[str]:
    d, t, h = good.split("-")
    return [
        "../x", f"../{good}", f"{good}-0", f"{d}-{t}", f"{d}-{t}-{h}-{h}", f"{d}-{t}-{h.upper()}",
        f"{d}-{t}-{h[:-1]}", f"{d}-{t}-{h}0", f"{d}{t}{h}", f"{d}-{t}-{h}\n", f" {good}", f"{good} ",
        f"{d[:4]}-{d[4:6]}-{d[6:]}-{t}-{h}", f"{d}_{t}_{h}",
        "".join(chr(0x0660 + int(ch)) for ch in d) + f"-{t}-{h}",        # 阿拉伯数字
        "".join(chr(0xFF10 + int(ch)) for ch in d) + f"-{t}-{h}",        # 全角数字
        ".origin", "%2e%2e", "",
    ]


def test_id写法不对_一律404_什么都不动(world):
    w = world
    sha = _put(w, NOTE, "正文")
    _del(w, NOTE, sha)
    good = _list(w)["items"][0]["id"]
    before = snapshot(_user(w))
    for bad in _bad_ids(good):
        assert trash.TRASH_ID.fullmatch(bad) is None or bad == good, bad
        with pytest.raises(files.ApiError) as ex:
            trash.parse_id(bad)
        assert ex.value.status == 404, bad
        from urllib.parse import quote
        q = quote(bad, safe="")
        for r in (w["c"].c.post(f"{TRASH}/{q}/restore", headers={"Host": DOMAIN, "Authorization": f"Bearer {w['ta']}"}),
                  w["c"].c.delete(f"{TRASH}/{q}", headers={"Host": DOMAIN, "Authorization": f"Bearer {w['ta']}"})):
            assert r.status_code in (404, 405), (bad, r.status_code)
    assert snapshot(_user(w)) == before
    assert _restore(w, good).status_code == 200


def test_隔离_B用A的id_列不到_恢复不了_删不掉(world):
    w = world
    sha = _put(w, NOTE, "A 的暗号")
    _del(w, NOTE, sha)
    tid = _list(w)["items"][0]["id"]
    before = snapshot(_user(w))
    out_b = _list(w, "b")
    assert out_b["items"] == [] and "A 的暗号" not in json.dumps(out_b, ensure_ascii=False)
    for r in (_restore(w, tid, "b"), _purge(w, tid, "b")):
        assert r.status_code == 404 and _err(r) == "not_found"
        assert NOTE not in r.get_data(as_text=True)
    assert snapshot(_user(w)) == before
    assert w["c"].get(w["tb"], NOTE).status_code == 404
    # B 有同名格子（同一个 id 不可能，但同名文件可以）：各删各的
    sha_b = _put(w, NOTE, "B 的", who="b")
    _del(w, NOTE, sha_b, who="b")
    tid_b = _list(w, "b")["items"][0]["id"]
    assert _purge(w, tid_b, "b").status_code == 200
    assert snapshot(_user(w)) == before


# ---------------------------------------------------------------- 彻底删除

def test_彻底删除_用量减少_审计只记路径和大小(world, caplog):
    w = world
    body = "秘密内容" * 500
    sha = _put(w, NOTE, body)
    _del(w, NOTE, sha)
    tid = _list(w)["items"][0]["id"]
    u0 = _usage(w)
    caplog.set_level(logging.INFO, logger="cloud.api")
    r = _purge(w, tid)
    assert r.status_code == 200 and r.get_json() == {"id": tid, "purged": True}
    u1 = _usage(w)
    assert u1["used_bytes"] < u0["used_bytes"] and u1["trash_bytes"] == 0 and u1["entries"] == u0["entries"] - 4
    assert _trash_dirs(w) == []
    rows = _audit(w, "private.trash_purged")
    assert rows == [{"actor": w["a"], "action": "private.trash_purged", "target": w["a"],
                     "detail": json.dumps({"path": NOTE, "size": len(body.encode())}, ensure_ascii=False)}]
    assert _purge(w, tid).status_code == 404
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "第一篇" not in logs and "秘密" not in logs


# ---------------------------------------------------------------- 自动清理

def _delete_at(w, path, body, when, who="a"):
    sha = _put(w, path, body, who=who)
    pv, cache = _pv_cache(w, who)
    files.delete(pv, cache, path, if_match=sha, now=when)


def _clean(w, now, days=30):
    conn = db.open_db(str(w["data"]))
    try:
        return private_trash.clean(str(w["data"]), conn, days=days, now=now)
    finally:
        conn.close()


def test_自动清理_30天边界前后各一个_只清过期的(world):
    w = world
    now = 1_800_000_000
    _delete_at(w, "Spark/笔记/过期.md", "旧", now - 30 * DAY)          # 正好满 30 天：清
    _delete_at(w, "Spark/笔记/没过期.md", "新", now - 30 * DAY + 1)    # 差 1 秒：留
    _delete_at(w, "Spark/笔记/B的.md", "B", now - 31 * DAY, who="b")
    out = _clean(w, now)
    assert out == {"expired": 2, "tmp": 0, "failed": 0}
    items = _list(w)["items"]
    assert [i["path"] for i in items] == ["Spark/笔记/没过期.md"]
    assert items[0]["expires_at"] == now + 1
    assert _list(w, "b")["items"] == []
    assert len(_trash_dirs(w)) == 1 and _trash_dirs(w, "b") == []      # 空的日期目录一并去掉
    rows = _audit(w, "private.trash_expired")
    assert sorted((r["actor"], r["target"], json.loads(r["detail"])["path"]) for r in rows) == sorted(
        [("worker", w["a"], "Spark/笔记/过期.md"), ("worker", w["b"], "Spark/笔记/B的.md")])
    assert all(set(json.loads(r["detail"])) == {"path", "size"} for r in rows)
    assert _clean(w, now)["expired"] == 0
    assert _clean(w, now + 1)["expired"] == 1


def test_自动清理_改保留天数_origin坏了的也按id的时间清(world):
    w = world
    now = 1_800_000_000
    _delete_at(w, "Spark/笔记/a.md", "a", now - 2 * DAY)
    (_only_slot(w) / files.ORIGIN_FILE).write_text("坏了")
    assert _clean(w, now, days=3)["expired"] == 0
    assert _clean(w, now, days=2)["expired"] == 1
    assert json.loads(_audit(w, "private.trash_expired")[0]["detail"]) == {"path": None, "size": 1}


def test_自动清理_每个账号的过时临时文件都清_没建过库的账号跳过(tmp_path):
    data = make_data_root(tmp_path, [(EMAIL_A, "user"), (EMAIL_B, "user"), ("c@example.com", "user")])
    app = api_app.create_app(str(data), DOMAIN)
    c = Client(app)
    for e in (EMAIL_A, EMAIL_B):
        c.tree(c.token(e))
    now = time.time()
    old = now - files.STALE_TMP_SECONDS - 60
    stale = {}
    for e in (EMAIL_A, EMAIL_B):
        tmp = data / vaults.USERS_DIR / account_id(data, e) / vaults.TMP_DIR
        s = tmp / ("a" * 32 + ".tmp")
        s.write_bytes(b"x" * 100)
        os.utime(s, (old, old))
        (tmp / ("b" * 32 + ".tmp")).write_bytes(b"y")                   # 新的：不动
        stale[e] = s
    conn = db.open_db(str(data))
    try:
        out = private_trash.clean(str(data), conn, days=30, now=now)
    finally:
        conn.close()
    assert out == {"expired": 0, "tmp": 2, "failed": 0}
    for e in (EMAIL_A, EMAIL_B):
        assert not stale[e].exists() and (stale[e].parent / ("b" * 32 + ".tmp")).exists()
    assert not (data / vaults.USERS_DIR / account_id(data, "c@example.com")).exists()   # 不顺手建目录


def test_自动清理_一个账号的库锁被占_别的账号照常(world):
    w = world
    now = 1_800_000_000
    _delete_at(w, "Spark/笔记/a.md", "a", now - 40 * DAY)
    _delete_at(w, "Spark/笔记/b.md", "b", now - 40 * DAY, who="b")
    pv_a, _ = _pv_cache(w, "a")
    import cloud.private.files as F
    orig = F._locked

    def short(pv, timeout):
        return orig(pv, 0.05)
    with vaults.vault_lock(pv_a, 1.0):
        F._locked = short
        try:
            out = _clean(w, now)
        finally:
            F._locked = orig
    assert out["expired"] == 1 and out["failed"] == 1
    assert len(_list(w)["items"]) == 1 and _list(w, "b")["items"] == []


def test_worker_一天只清一次(world):
    w = world
    now = 1_800_000_000
    _delete_at(w, "Spark/笔记/a.md", "a", now - 40 * DAY)
    logs = []
    fake = SimpleNamespace(settings=SimpleNamespace(data_root=str(w["data"]), trash_days=30),
                           _private_clean_day=None, log=logs.append)
    fake.beat = lambda conn, k, v="": scheduler.Worker.beat(fake, conn, k, v)
    conn = db.open_db(str(w["data"]))
    try:
        out = scheduler.Worker.clean_private(fake, conn, today="2027-01-15", now=now)
        assert out["expired"] == 1
        _delete_at(w, "Spark/笔记/b.md", "b", now - 40 * DAY)
        assert scheduler.Worker.clean_private(fake, conn, today="2027-01-15", now=now) is None
        fake._private_clean_day = None                                   # 重启：靠库里的标记
        assert scheduler.Worker.clean_private(fake, conn, today="2027-01-15", now=now) is None
        assert scheduler.Worker.clean_private(fake, conn, today="2027-01-16", now=now)["expired"] == 1
    finally:
        conn.close()
    assert all("Spark/" not in m for m in logs)


def test_worker配置_回收区天数来自cloud_json(tmp_path):
    from cloud import config
    root = tmp_path / "d"
    root.mkdir()
    (root / "cloud.json").write_text(json.dumps({"private_trash_days": 7}), encoding="utf-8")
    cfg = config.load(SimpleNamespace(data_root=str(root)), {})
    assert config.load_private(cfg, {}).trash_days == 7
    assert config.load_private(cfg, {"SPARK_CLOUD_PRIVATE_TRASH_DAYS": "2"}).trash_days == 2
    for bad in (0, -1, "x"):
        (root / "cloud.json").write_text(json.dumps({"private_trash_days": bad}), encoding="utf-8")
        with pytest.raises(config.ConfigError):
            config.load_private(config.load(SimpleNamespace(data_root=str(root)), {}), {})


def test_server把回收区天数交给接口应用(tmp_path, monkeypatch):
    from cloud.api import server
    from cloud.config import CloudConfig
    data = make_data_root(tmp_path, [])
    (data / "cloud.json").write_text('{"private_trash_days": 9}', encoding="utf-8")
    got = {}

    def fake_make_server(host, port, app, **kw):
        got["limits"] = app.extensions["spark_private_limits"]
        raise OSError("不真的绑端口")

    monkeypatch.setattr(server, "make_server", fake_make_server)
    with pytest.raises(OSError):
        server.build_server(CloudConfig(data_root=str(data), domain=DOMAIN, port=0))
    assert got["limits"].trash_days == 9


def test_列出和用量的保留天数跟配置一致(tmp_path):
    w = _new_world(tmp_path, trash_days=5)
    assert _list(w)["retention_days"] == 5
    assert _usage(w)["trash"] == {"retention_days": 5}


# ---------------------------------------------------------------- v0.4 整段审查后补

def test_自动清理_分批拿库锁_每批最多EXPIRE_BATCH个(world, monkeypatch):
    w = world
    now = 1_800_000_000
    for i in range(5):
        _delete_at(w, f"Spark/笔记/{i}.md", str(i), now - 40 * DAY + i)
    monkeypatch.setattr(trash, "EXPIRE_BATCH", 2)
    orig = files._locked
    held = []

    def counting(pv, timeout):
        held.append(pv.account_id)
        return orig(pv, timeout)
    monkeypatch.setattr(files, "_locked", counting)
    out = _clean(w, now)
    assert out == {"expired": 5, "tmp": 0, "failed": 0}
    # a：3 批清回收区，1 次清临时文件；b：回收区没有过期的不拿锁，1 次清临时文件
    assert held.count(w["a"]) == 4 and held.count(w["b"]) == 1
    assert _list(w)["items"] == [] and len(_audit(w, "private.trash_expired")) == 5


def test_自动清理_两批之间被本人恢复的格子_跳过(world, monkeypatch):
    w = world
    now = 1_800_000_000
    _delete_at(w, "Spark/笔记/留下.md", "留", now - 40 * DAY)
    _delete_at(w, "Spark/笔记/清掉.md", "清", now - 40 * DAY + 1)
    keep = [i["id"] for i in _list(w)["items"] if i["path"] == "Spark/笔记/留下.md"][0]
    orig = files._locked
    first = []

    def restore_first(pv, timeout):
        if not first:                       # 找完过期格子、第一次拿锁之前：本人恢复了一个
            first.append(1)
            assert _restore(w, keep).status_code == 200
        return orig(pv, timeout)
    monkeypatch.setattr(files, "_locked", restore_first)
    assert _clean(w, now)["expired"] == 1
    monkeypatch.setattr(files, "_locked", orig)
    assert w["c"].get(w["ta"], "Spark/笔记/留下.md").status_code == 200
    assert [json.loads(r["detail"])["path"] for r in _audit(w, "private.trash_expired")] == ["Spark/笔记/清掉.md"]


def test_彻底删除_删到一半出错_审计已记_格子还在_能再删(world, monkeypatch):
    w = world
    sha = _put(w, NOTE, "正文")
    _del(w, NOTE, sha)
    tid = _list(w)["items"][0]["id"]

    def broken(*a, **k):
        raise OSError("磁盘出错")
    conn = db.open_db(str(w["data"]))
    try:
        with monkeypatch.context() as m, pytest.raises(OSError):
            m.setattr(trash.shutil, "rmtree", broken)      # 只在这一段里坏；不动别的 monkeypatch（守卫）
            trash.purge(*_pv_cache(w), tid, conn)
    finally:
        conn.close()
    assert len(_audit(w, "private.trash_purged")) == 1          # 先记审计：不会删了却没有审计
    assert [i["id"] for i in _list(w)["items"]] == [tid]
    assert _purge(w, tid).status_code == 200
    assert _list(w)["items"] == [] and len(_audit(w, "private.trash_purged")) == 2


def test_彻底删除_空日期目录去不掉_不算失败(world, monkeypatch):
    w = world
    sha = _put(w, NOTE, "正文")
    _del(w, NOTE, sha)
    tid = _list(w)["items"][0]["id"]

    def broken(*a, **k):
        raise PermissionError("去不掉")
    monkeypatch.setattr(trash, "_rmdir_if_empty", broken)
    assert _purge(w, tid).status_code == 200
    assert _list(w)["items"] == []


def test_自动清理_不合格式的日期目录和格子目录_不动(world):
    w = world
    now = 1_800_000_000
    t = _user(w) / vaults.TRASH_DIR
    odd = [t / "不是日期" / "101530-0123456789abcdef",              # 日期目录名不合格式
           t / "2000-01-01" / "乱写的",                             # 格子目录名不合格式
           t / "2000-01-01" / "1015300123456789abcdef",            # 少了连字符
           t / "2000-02-30" / "101530-0123456789abcdef",           # 日期不存在
           t / "2000-01-01" / "256199-0123456789abcdef"]           # 时刻不存在
    for d in odd:
        d.mkdir(parents=True)
        (d / "a.md").write_text("留着")
    assert _clean(w, now)["expired"] == 0
    for d in odd:
        assert (d / "a.md").read_text() == "留着"
    assert _audit(w, "private.trash_expired") == []


def test_清过时临时文件_只清普通文件_同名的目录和FIFO不动(world):
    w = world
    pv, cache = _pv_cache(w)
    tmp = _user(w) / vaults.TMP_DIR
    old = time.time() - files.STALE_TMP_SECONDS - 60
    d = tmp / ("c" * 32 + ".tmp")
    d.mkdir()
    fifo = tmp / ("d" * 32 + ".tmp")
    os.mkfifo(fifo)
    f = tmp / ("e" * 32 + ".tmp")
    f.write_bytes(b"x")
    for p in (d, fifo, f):
        os.utime(p, (old, old), follow_symlinks=False)
    assert files.sweep_stale_tmp(pv, cache) == 1
    assert d.is_dir() and fifo.exists() and not f.exists()
