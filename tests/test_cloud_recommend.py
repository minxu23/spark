"""Spark Cloud v0.3 第 b 批：推荐公共条目、GET /square、/latest 的 rec_count、管理员下架
（temp/cloud-v0.4-spec.md 第 4 节、8.4、8.5 节；temp/cloud-分类订阅和广场-spec.md 4.4 节）。

核对：没昵称 403 不占名额；私有路径和不是条目的 path 一律 404 且跟不存在的逐字节相同；幂等；限速（撤回再推荐也算、被拒的不算、
滚动窗口）；附言规则；500 条上限；停用账号、管理员下架后不显示；B 撤不了 A 的推荐；/square 的顺序、分页、推荐人上限、
没有邮箱和账号 id；广场剪藏（square_items）的接口缝；主机命令；管理后台页面。
数据根目录、数据库、公共库都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。假密码不打印。
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import passwords, recommend, service, store  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.api import square as api_square  # noqa: E402
from cloud.console import app as console_app  # noqa: E402
from cloud.private import vaults  # noqa: E402
from tests.test_cloud_api_catalog import (Client, DOMAIN, PW, _reconcile, _row, _show, _sub, _write,  # noqa: E402
                                          _write_subs)
from tests.test_cloud_console_pages import Browser, login  # noqa: E402

EMAILS = {"A": "a@example.com", "B": "b@example.com", "C": "c@example.com"}
ADMIN = "admin@example.com"
NICKS = {"A": "小王", "B": "Alice", "C": "老李"}

E1 = "Spark/播客/节目一/notes/001_第一期.md"
E2 = "Spark/播客/节目一/speech/002_第二期.md"
F1 = "Spark/播客/节目二/speech/001_二台一.md"
T1 = "Spark/信息/订阅一/20261105_文章一.md"
G1 = "Spark/播客/旧节目/speech/001_旧一.md"
LOOSE = "Spark/播客/节目一/notes/散文档.md"
IMAGE = "Spark/播客/节目一/attachments/a.png"
PRIVATE = "Spark/笔记/私有.md"
ITEMS = [E1, E2, F1, T1]


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def world(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    ids = {k: service.create_account(conn, e, PW)["id"] for k, e in EMAILS.items()}
    service.create_account(conn, ADMIN, PW, role="admin")
    conn.close()
    from cloud.public import library
    lib = library.locate(str(data))
    library.ensure(lib)
    spark = pathlib.Path(lib.spark_dir)
    p1 = _show(spark, "播客/节目一", [
        _row("e1", 1, "第一期", "20261101", note_relative_path="notes/001_第一期.md",
             speech_relative_path="speech/001_第一期.md"),
        _row("e2", 2, "第二期", "20261103", speech_relative_path="speech/002_第二期.md"),
    ])
    _write(p1 / "notes/散文档.md", "不在处理记录里的散文档")
    (p1 / "attachments").mkdir()
    (p1 / "attachments/a.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    p2 = _show(spark, "播客/节目二", [_row("f1", 1, "二台一", "20261103", speech_relative_path="speech/001_二台一.md")])
    t1 = _show(spark, "信息/订阅一", [_row("t1", 1, "文章一", "20261105", relative_path="20261105_文章一.md")],
               content_type=None)
    p3 = _show(spark, "播客/旧节目", [_row("g1", 1, "旧一", "20261001", speech_relative_path="speech/001_旧一.md")])
    base = [_sub("p1", "节目一", "podcast", p1), _sub("p2", "节目二", "podcast", p2),
            _sub("t1", "订阅一", "track", t1)]
    _write_subs(data, base + [_sub("p3", "旧节目", "podcast", p3)])
    _reconcile(data)
    _write_subs(data, base)                       # p3 从列表里拿掉：它的文件还在，但不再是「在目录里」的条目
    _reconcile(data)
    app = api_app.create_app(str(data), DOMAIN)
    c = Client(app)
    tok = {k: c.token(e) for k, e in EMAILS.items()}
    w = {"data": data, "tmp": tmp_path, "lib": lib, "spark": spark, "app": app, "c": c, "tok": tok, "ids": ids}
    for k in EMAILS:
        assert c.call("PUT", "/api/v1/account/nickname", token=tok[k], body={"nickname": NICKS[k]}).status_code == 200
    return w


def _conn(w):
    return db.open_db(str(w["data"]))


def _post(w, who, path, note=None):
    body = {"path": path}
    if note is not None:
        body["note"] = note
    return w["c"].call("POST", "/api/v1/recommend", token=w["tok"][who], body=body)


def _delete(w, who, path):
    return w["c"].call("DELETE", "/api/v1/recommend", token=w["tok"][who], query={"path": path})


def _list(w, who, path):
    return w["c"].call("GET", "/api/v1/recommendations", token=w["tok"][who], query={"path": path})


def _square(w, who="A", cursor=None):
    return w["c"].call("GET", "/api/v1/square", token=w["tok"][who], query={"cursor": cursor} if cursor else None)


def _code(r):
    return r.get_json()["error"]["code"]


def _slots(w, who):
    conn = _conn(w)
    try:
        return conn.execute("SELECT COUNT(*) FROM login_attempts WHERE key_hash = ?",
                            (recommend.limit_key(w["ids"][who]),)).fetchone()[0]
    finally:
        conn.close()


def _set_time(w, who, path, at):
    conn = _conn(w)
    try:
        conn.execute("UPDATE recommendations SET first_at = ? WHERE account_id = ? AND path = ?",
                     (at, w["ids"][who], path))
    finally:
        conn.close()


def _rec_id(w, who, path):
    conn = _conn(w)
    try:
        return conn.execute("SELECT id FROM recommendations WHERE account_id = ? AND path = ?",
                            (w["ids"][who], path)).fetchone()["id"]
    finally:
        conn.close()


# ---------------------------------------------------------------- 要登录

@pytest.mark.parametrize("method, path", [("POST", "/api/v1/recommend"), ("DELETE", "/api/v1/recommend"),
                                          ("GET", "/api/v1/recommendations"), ("GET", "/api/v1/square")])
def test_不登录_401(world, method, path):
    r = world["c"].call(method, path, body={"path": E1} if method == "POST" else None, query={"path": E1})
    assert r.status_code == 401


# ---------------------------------------------------------------- 推荐、幂等

def test_推荐_第一次created_重复不新增_改附言created_false(world):
    r = _post(world, "A", E1, "第 40 分钟那段最清楚")
    assert r.status_code == 200
    assert r.get_json() == {"path": E1, "recommended": True, "created": True, "note": "第 40 分钟那段最清楚", "count": 1}
    r = _post(world, "A", E1, "第 40 分钟那段最清楚")
    assert r.get_json()["created"] is False and r.get_json()["count"] == 1
    r = _post(world, "A", E1, "改了")
    assert r.get_json()["created"] is False and r.get_json()["note"] == "改了"
    r = _post(world, "B", E1)
    assert r.get_json()["created"] is True and r.get_json()["count"] == 2 and r.get_json()["note"] == ""
    _set_time(world, "A", E1, 1000)
    _set_time(world, "B", E1, 2000)
    assert [x["note"] for x in _list(world, "C", E1).get_json()["items"]] == ["", "改了"]


def test_撤回_幂等_撤回后再推荐是新推荐(world):
    _post(world, "A", E1, "甲")
    r = _delete(world, "A", E1)
    assert r.status_code == 200 and r.get_json() == {"path": E1, "recommended": False, "count": 0}
    assert _delete(world, "A", E1).status_code == 200                     # 重复撤回
    assert _delete(world, "A", E2).status_code == 200                     # 没推荐过也成功
    r = _post(world, "A", E1, "乙")
    assert r.get_json()["created"] is True and r.get_json()["count"] == 1
    conn = _conn(world)
    try:
        assert conn.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0] == 1          # 撤回不删行，再推荐复用
    finally:
        conn.close()


def test_B撤不了A的推荐(world):
    """隔离：DELETE 只作用于自己的行。"""
    _post(world, "A", E1, "A 的话")
    _post(world, "B", E1)
    assert _delete(world, "B", E1).status_code == 200
    got = _list(world, "C", E1).get_json()
    assert got["count"] == 1 and [x["nickname"] for x in got["items"]] == ["小王"]
    conn = _conn(world)
    try:
        assert conn.execute("SELECT withdrawn_at FROM recommendations WHERE account_id = ? AND path = ?",
                            (world["ids"]["A"], E1)).fetchone()[0] is None
    finally:
        conn.close()
    # 夹带别人的账号参数也不起作用
    r = world["c"].call("DELETE", "/api/v1/recommend", token=world["tok"]["B"],
                        query={"path": E1, "account": world["ids"]["A"], "account_id": world["ids"]["A"]})
    assert r.status_code == 200
    got = _list(world, "C", E1).get_json()
    assert got["count"] == 1 and got["items"][0]["nickname"] == "小王"


def test_mine和别人的附言_只有昵称_没有邮箱和账号id(world):
    _post(world, "A", E1, "A 的附言")
    _post(world, "B", E1, "B 的附言")
    r = _list(world, "A", E1)
    got = r.get_json()
    assert {x["nickname"]: x["mine"] for x in got["items"]} == {"小王": True, "Alice": False}
    assert all(set(x) == {"nickname", "note", "at", "mine"} for x in got["items"])
    texts = [r.get_data(as_text=True), _square(world).get_data(as_text=True),
             _post(world, "C", E1).get_data(as_text=True), _delete(world, "C", E1).get_data(as_text=True)]
    for text in texts:
        for e in EMAILS.values():
            assert e not in text
        for aid in world["ids"].values():
            assert aid not in text
    other = _list(world, "B", E1).get_json()
    assert {x["nickname"]: x["mine"] for x in other["items"]} == {"小王": False, "Alice": True}      # 看不到别人的 mine


# ---------------------------------------------------------------- 昵称、path

def test_没昵称_403_不占限速名额(world):
    conn = _conn(world)
    try:
        conn.execute("UPDATE accounts SET nickname = NULL, nickname_key = NULL WHERE id = ?", (world["ids"]["B"],))
    finally:
        conn.close()
    r = _post(world, "B", E1)
    assert r.status_code == 403 and _code(r) == "nickname_required"
    assert _slots(world, "B") == 0
    assert _list(world, "B", E1).status_code == 200            # 能看列表
    assert _square(world, "B").status_code == 200


def test_私有路径不能推荐_跟不存在的路径逐字节相同(world):
    pv = vaults.locate(str(world["data"]), world["ids"]["A"])
    (world["data"] / "users").mkdir(mode=0o700, exist_ok=True)
    vaults.ensure(pv)
    (pathlib.Path(pv.vault_root) / "Spark" / "笔记").mkdir(parents=True, exist_ok=True)
    (pathlib.Path(pv.vault_root) / PRIVATE).write_text("私有内容", encoding="utf-8")
    assert (pathlib.Path(pv.vault_root) / PRIVATE).is_file()
    for who in ("A", "B"):
        priv = _post(world, who, PRIVATE)
        none = _post(world, who, "Spark/笔记/不存在.md")
        assert priv.status_code == 404 and _code(priv) == "not_found"
        assert priv.get_data() == none.get_data()
        assert _list(world, who, PRIVATE).get_data() == _list(world, who, "Spark/笔记/不存在.md").get_data()
    assert _slots(world, "A") == 0


@pytest.mark.parametrize("path", [IMAGE, LOOSE, G1, "Spark/播客/节目一", "Spark/播客/节目一/notes/../speech/002_第二期.md",
                                  "/etc/passwd", "../x", "Spark/播客/节目一/.manifest.json", "x" * 2000,
                                  "Spark/播客/节目一/notes/001_第一期.md\x00"])
def test_不是可推荐条目的path_一律404(world, path):
    """图片、散文档、已拿掉订阅的文件、文件夹、..、绝对路径、处理记录。"""
    r = _post(world, "A", path)
    assert r.status_code == 404 and _code(r) == "not_found", path
    assert _slots(world, "A") == 0
    assert _list(world, "A", path).status_code == 404


def test_path缺了或类型不对_400_不占名额(world):
    for body in ({}, {"path": 3}, {"path": ["x"]}, {"path": E1, "note": 5}):
        r = world["c"].call("POST", "/api/v1/recommend", token=world["tok"]["A"], body=body)
        assert r.status_code == 400, body
    r = world["c"].call("DELETE", "/api/v1/recommend", token=world["tok"]["A"])
    assert r.status_code == 400
    r = world["c"].call("GET", "/api/v1/recommendations", token=world["tok"]["A"], query={"path": [E1, E2]})
    assert r.status_code == 400
    assert _slots(world, "A") == 0


def test_拿掉订阅后_条目不能再推荐_已有推荐不显示_恢复后又显示(world):
    _post(world, "A", F1, "好")
    assert [x["path"] for x in _square(world).get_json()["items"]] == [F1]
    subs = json.loads(pathlib.Path(world["lib"].subscriptions_path).read_text(encoding="utf-8"))
    _write_subs(world["data"], [s for s in subs if s["id"] != "p2"])
    _reconcile(world["data"])
    assert _post(world, "B", F1).status_code == 404
    assert _square(world).get_json()["items"] == []
    _write_subs(world["data"], subs)
    _reconcile(world["data"])
    assert [x["path"] for x in _square(world).get_json()["items"]] == [F1]


# ---------------------------------------------------------------- 附言

@pytest.mark.parametrize("note, ok", [
    ("字" * 140, True), ("字" * 141, False), ("a\nb", False), ("a\rb", False), ("a\tb", False),
    ("零​宽", False), ("双‮向", False), ("控\x07制", False), ("  首尾空白  ", True),
    ("填\u3164充", False), ("\u3164", False), ("变\ufe0f体", False), ("连\u034f接", False), ("蒙\u180e古", False),
    ("标\U000e0100签", False), ("半\uffa0角", False), ("软\u00ad连", False),
    ("é" * 140, True),            # 140 个 NFC 字符（NFD 写法是 280 个码位）
    ("é" * 141, False), ("", True), ("😀表情可以", True),
])
def test_附言规则(world, note, ok):
    r = _post(world, "A", E1, note)
    assert r.status_code == (200 if ok else 400), repr(note)
    if ok:
        assert r.get_json()["note"] == note.strip().replace("é", "é") or r.get_json()["note"] == note.strip()
    else:
        assert _code(r) == "bad_note"
        assert _slots(world, "A") == 0


def test_推荐附言和昵称用同一张不可见字符表():
    """common.invisible_char 判为看不见的字符，附言和昵称都拒收（扫 U+0000–U+FFFF 和 U+E0100）。"""
    from cloud.accounts import common, nicknames
    hits = 0
    for cp in list(range(0x10000)) + [0xE0001, 0xE0100, 0xE01EF]:
        if 0xD800 <= cp <= 0xDFFF:
            continue
        c = chr(cp)
        if not common.invisible_char(c):
            continue
        hits += 1
        with pytest.raises(ValueError):
            recommend.clean_note(f"a{c}b")
        with pytest.raises(nicknames.NicknameError):
            nicknames.normalize(f"ab{c}")
    assert hits > 100


# ---------------------------------------------------------------- 限速

def test_第21次429_带RetryAfter_窗口是滚动的(world):
    for _ in range(20):
        assert _post(world, "A", E1).status_code == 200
    r = _post(world, "A", E1)
    assert r.status_code == 429 and _code(r) == "rate_limited" and int(r.headers["Retry-After"]) >= 1
    assert _post(world, "B", E1).status_code == 200                        # 别人不受影响
    conn = _conn(world)
    try:
        conn.execute("UPDATE login_attempts SET at = at - 86401 WHERE key_hash = ?", (recommend.limit_key(world["ids"]["A"]),))
    finally:
        conn.close()
    assert _post(world, "A", E1).status_code == 200                        # 滑出 24 小时就放出来了


def test_撤回后再推荐算两次_撤回本身不算(world):
    """变异：撤回后再推荐不计数，这条要失败。"""
    for i in range(10):
        assert _post(world, "A", E1, f"n{i}").status_code == 200
        assert _delete(world, "A", E1).status_code == 200
    assert _slots(world, "A") == 10
    for i in range(10):
        assert _post(world, "A", E2).status_code == 200
    assert _slots(world, "A") == 20
    assert _post(world, "A", E1).status_code == 429
    assert _delete(world, "A", E1).status_code == 200                      # 限速时仍能撤回


def test_被404_400_403_409拒的不占名额(world):
    for _ in range(30):
        assert _post(world, "A", "Spark/没有.md").status_code == 404
        assert _post(world, "A", E1, "x" * 200).status_code == 400
    conn = _conn(world)
    try:
        recommend.block_path(conn, E2)
    finally:
        conn.close()
    for _ in range(30):
        r = _post(world, "A", E2)
        assert r.status_code == 409 and _code(r) == "recommend_hidden"
    assert _slots(world, "A") == 0
    for _ in range(20):
        assert _post(world, "A", E1).status_code == 200
    assert _post(world, "A", E1).status_code == 429


def test_限速的键是recommend加账号id_剪藏推荐共用(world):
    from cloud.accounts import ratelimit
    assert recommend.limit_key("abc") == ratelimit.key("recommend", "", "abc")
    assert recommend.LIMIT_PER_WINDOW == 20 and recommend.WINDOW_SECONDS == 24 * 3600


# ---------------------------------------------------------------- 500 条上限

def _fill(w, who, n):
    conn = _conn(w)
    try:
        from cloud.db.connection import transaction
        with transaction(conn):
            for i in range(n):
                conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                             " VALUES (?, ?, ?, '', 1, 1)", (f"fill{i:028d}", w["ids"][who], f"Spark/假/{i}.md"))
    finally:
        conn.close()


def test_500条上限_第501条409_不占名额_已有的改附言不受限(world):
    assert _post(world, "A", E1, "先推荐一条").status_code == 200
    _fill(world, "A", 499)                       # 加上上面那条正好 500
    r = _post(world, "A", E2)
    assert r.status_code == 409 and _code(r) == "too_many_recommendations"
    assert _slots(world, "A") == 1               # 只有第一条占着；这次被拒，退回了
    assert _post(world, "A", E1, "改附言").status_code == 200
    assert _delete(world, "A", E1).status_code == 200
    assert _post(world, "A", E2).status_code == 200      # 撤回一条以后又有空位
    assert _post(world, "A", E1).status_code == 409      # 再推荐 E1 也是新增，满了


# ---------------------------------------------------------------- 停用账号、管理员下架

def test_停用账号_count少一_推荐人里没有它_恢复后回来(world):
    _post(world, "A", E1, "甲")
    _post(world, "B", E1, "乙")
    assert _list(world, "C", E1).get_json()["count"] == 2
    conn = _conn(world)
    try:
        store.set_status(conn, EMAILS["B"], "disabled")
    finally:
        conn.close()
    got = _list(world, "C", E1).get_json()
    assert got["count"] == 1 and [x["nickname"] for x in got["items"]] == ["小王"]
    sq = _square(world, "C").get_json()["items"][0]
    assert sq["rec_count"] == 1 and [x["nickname"] for x in sq["recommenders"]] == ["小王"]
    conn = _conn(world)
    try:
        store.set_status(conn, EMAILS["B"], "active")
    finally:
        conn.close()
    assert _list(world, "C", E1).get_json()["count"] == 2


def test_管理员下架一条_count少一_再推荐409_撤回成功_恢复后显示_写审计(world):
    _post(world, "A", E1, "好")
    _post(world, "B", E1, "不当的附言")
    rid = _rec_id(world, "B", E1)
    conn = _conn(world)
    try:
        recommend.hide(conn, rid, actor="admin-x")
    finally:
        conn.close()
    assert _list(world, "C", E1).get_json()["count"] == 1
    r = _post(world, "B", E1, "换个附言想蒙混")
    assert r.status_code == 409 and _code(r) == "recommend_hidden"
    conn = _conn(world)
    try:
        assert conn.execute("SELECT note FROM recommendations WHERE id = ?", (rid,)).fetchone()[0] == "不当的附言"
    finally:
        conn.close()
    assert _delete(world, "B", E1).status_code == 200
    conn = _conn(world)
    try:
        recommend.unhide(conn, rid, actor="admin-x")
        acts = [(r["action"], r["actor"], r["target"]) for r in conn.execute(
            "SELECT action, actor, target FROM audit_log WHERE action LIKE 'recommend.%' ORDER BY id")]
    finally:
        conn.close()
    assert acts == [("recommend.hide", "admin-x", rid), ("recommend.unhide", "admin-x", rid)]
    assert _list(world, "C", E1).get_json()["count"] == 1        # 撤回过了，恢复下架不会让它回来
    assert _post(world, "B", E1).get_json()["created"] is True


def test_管理员整篇下架_任何人POST都409_广场不显示_恢复后照常(world):
    _post(world, "A", E1, "好")
    conn = _conn(world)
    try:
        assert recommend.block_path(conn, E1, actor="admin-x") is True
        assert recommend.block_path(conn, E1, actor="admin-x") is False          # 重复调结果一样，只审计一次
    finally:
        conn.close()
    for who in ("A", "B", "C"):
        r = _post(world, who, E1)
        assert r.status_code == 409 and _code(r) == "recommend_hidden"
    assert _delete(world, "A", E1).status_code == 200
    assert _square(world).get_json()["items"] == []
    conn = _conn(world)
    try:
        assert recommend.unblock_path(conn, E1, actor="admin-x") is True
        acts = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'square.%' ORDER BY id")]
    finally:
        conn.close()
    assert acts == ["square.hide", "square.unhide"]
    assert _post(world, "B", E1).status_code == 200


def test_推荐id前缀_不唯一或不存在就NotFound(world):
    _post(world, "A", E1)
    rid = _rec_id(world, "A", E1)
    conn = _conn(world)
    try:
        assert recommend.hide(conn, rid[:8])["id"] == rid
        for bad in ("", "zz", "abc", rid + "0", "G" * 10):
            with pytest.raises(recommend.NotFound):
                recommend.hide(conn, bad)
    finally:
        conn.close()


# ---------------------------------------------------------------- /latest 的 rec_count、/square

def _follow_all(w, who="A"):
    for sid in ("p1", "p2", "t1"):
        assert w["c"].call("PUT", f"/api/v1/follows/{sid}", token=w["tok"][who]).status_code == 200


def test_订阅拿掉后_latest的rec_count回0_DELETE的count也回0_恢复后照旧(world):
    """已关注、订阅已拿掉的旧条目：/latest 照样列出来，但 rec_count 是 0，跟 /square 一致。"""
    _follow_all(world, "C")
    _post(world, "A", F1)
    _post(world, "B", F1)
    _post(world, "A", E1)

    def counts():
        items = world["c"].call("GET", "/api/v1/latest", token=world["tok"]["C"]).get_json()["items"]
        return {x["path"]: x["rec_count"] for x in items}
    assert counts()[F1] == 2
    subs = json.loads(pathlib.Path(world["lib"].subscriptions_path).read_text(encoding="utf-8"))
    _write_subs(world["data"], [s for s in subs if s["id"] != "p2"])
    _reconcile(world["data"])
    got = counts()
    assert got[F1] == 0 and got[E1] == 1                        # F1 还在 /latest（关注过的旧内容），但不计推荐
    r = _delete(world, "B", F1)
    assert r.status_code == 200 and r.get_json()["count"] == 0
    assert _delete(world, "A", E1).get_json()["count"] == 0     # 还可推荐的条目照实数：A 撤回以后是 0
    _post(world, "A", E1)
    assert _delete(world, "C", E1).get_json()["count"] == 1     # C 没推荐过，撤回照样成功，count 是实数
    _write_subs(world["data"], subs)
    _reconcile(world["data"])
    assert counts()[F1] == 1                                    # 恢复后 A 的推荐又算上（B 已撤回）


def test_latest的rec_count_跟square的rec_count一致(world):
    _follow_all(world, "C")
    _post(world, "A", E1)
    _post(world, "B", E1)
    _post(world, "A", E2)
    items = world["c"].call("GET", "/api/v1/latest", token=world["tok"]["C"]).get_json()["items"]
    by_path = {x["path"]: x["rec_count"] for x in items}
    assert by_path == {E1: 2, E2: 1, F1: 0, T1: 0}
    sq = {x["path"]: x["rec_count"] for x in _square(world, "C").get_json()["items"]}
    assert sq == {E1: 2, E2: 1}
    _delete(world, "A", E1)
    items = world["c"].call("GET", "/api/v1/latest", token=world["tok"]["C"]).get_json()["items"]
    assert {x["path"]: x["rec_count"] for x in items}[E1] == 1


def test_square_字段_不按关注过滤_按最近一次推荐排(world):
    _post(world, "A", E1, "甲")
    _post(world, "B", F1, "乙")
    _post(world, "C", T1, "丙")
    _set_time(world, "A", E1, 1000)
    _set_time(world, "B", F1, 3000)
    _set_time(world, "C", T1, 2000)
    r = _square(world, "C")                              # C 什么都没关注，照样看得到
    got = r.get_json()
    assert [x["path"] for x in got["items"]] == [F1, T1, E1] and got["next_cursor"] is None
    first = got["items"][0]
    assert set(first) == {"path", "kind", "title", "source", "date", "sub_name", "rec_count", "recommenders", "last_at"}
    assert first["kind"] == "episode" and first["title"] == "二台一" and first["date"] == "2026-11-03"
    assert first["last_at"] == 3000 and first["rec_count"] == 1
    assert first["recommenders"] == [{"nickname": "Alice", "note": "乙", "at": 3000}]
    assert [x["kind"] for x in got["items"]] == ["episode", "article", "episode"]
    _post(world, "C", E1, "又有人推荐")                      # 新推荐让它排到最前
    assert [x["path"] for x in _square(world).get_json()["items"]][0] == E1


def test_square_同一条目_最后推荐的时刻是各条里最大的_推荐人最近的在前(world):
    _post(world, "A", E1, "甲")
    _post(world, "B", E1, "乙")
    _set_time(world, "A", E1, 500)
    _set_time(world, "B", E1, 900)
    it = _square(world).get_json()["items"][0]
    assert it["last_at"] == 900 and it["rec_count"] == 2
    assert [x["nickname"] for x in it["recommenders"]] == ["Alice", "小王"]


def test_square_推荐人最多20个_rec_count是全部(world):
    conn = _conn(world)
    try:
        from cloud.db.connection import transaction
        with transaction(conn):
            for i in range(25):
                aid = f"extra{i:027d}"
                conn.execute("INSERT INTO accounts (id, email, password_hash, role, status, auth_epoch, created_at,"
                             " password_changed_at, nickname, nickname_key) VALUES (?, ?, 'x', 'user', 'active', 0, 1, 1, ?, ?)",
                             (aid, f"e{i}@example.com", f"同事{i:02d}", f"同事{i:02d}"))
                conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                             " VALUES (?, ?, ?, '', ?, ?)", (f"rec{i:029d}", aid, E1, 100 + i, 100 + i))
    finally:
        conn.close()
    _post(world, "A", E1)
    it = _square(world).get_json()["items"][0]
    assert it["rec_count"] == 26 and len(it["recommenders"]) == 20
    assert it["recommenders"][0]["nickname"] == "小王"                          # 最近的在前
    ats = [x["at"] for x in it["recommenders"]]
    assert ats == sorted(ats, reverse=True)


def test_square_分页每页50_游标翻页不重不漏(world, monkeypatch):
    assert api_square.PAGE_SIZE == 50
    monkeypatch.setattr(api_square, "PAGE_SIZE", 2)
    for i, p in enumerate((E1, E2, F1, T1)):
        _post(world, "A", p)
        _set_time(world, "A", p, 100 + i)
    seen, cursor, pages = [], None, 0
    while True:
        got = _square(world, "B", cursor).get_json()
        seen += [x["path"] for x in got["items"]]
        cursor = got["next_cursor"]
        pages += 1
        assert pages < 10
        if cursor is None:
            break
    assert seen == [T1, F1, E2, E1] and pages == 2
    # 同一时刻的条目：靠 path 定先后，翻页也不重不漏
    for p in ITEMS:
        _set_time(world, "A", p, 777)
    seen, cursor = [], None
    while True:
        got = _square(world, "B", cursor).get_json()
        seen += [x["path"] for x in got["items"]]
        cursor = got["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(ITEMS) and seen == sorted(ITEMS, reverse=True)


@pytest.mark.parametrize("cursor", ["!!", "e30", "W10", "WzEsIngiLDJd", "x" * 600, "WyJhIiwiYiJd", "W3RydWUsInAiXQ"])
def test_square_坏游标_400(world, cursor):
    r = _square(world, "A", cursor)
    assert r.status_code == 400 and _code(r) == "bad_cursor"


def test_square_改昵称后推荐人显示新昵称(world):
    _post(world, "A", E1, "好")
    assert world["c"].call("PUT", "/api/v1/account/nickname", token=world["tok"]["A"],
                           body={"nickname": "老王"}).status_code == 200
    assert _square(world).get_json()["items"][0]["recommenders"][0]["nickname"] == "老王"
    assert _list(world, "B", E1).get_json()["items"][0]["nickname"] == "老王"


def test_square_空的时候是空列表(world):
    assert _square(world).get_json() == {"items": [], "next_cursor": None}


def test_square_广场剪藏的接口缝_只有active的出现_hidden和draft不出现(world):
    """第 c 批把剪藏写进 square_items；这一批只读：status = active 且文件在公共库里能下载。"""
    clip = "Spark/广场/2026-12/20261205_剪藏标题.md"
    _write(pathlib.Path(world["lib"].vault_root) / clip, "# 剪藏标题\n正文\n")
    conn = _conn(world)
    try:
        for i, (st, path) in enumerate((("active", clip), ("draft", "Spark/广场/2026-12/草稿.md"),
                                        ("hidden", "Spark/广场/2026-12/隐藏.md"))):
            conn.execute("INSERT INTO square_items (id, path, link_key, kind, title, source, date, created_by, created_at,"
                         " status) VALUES (?, ?, ?, 'clip', ?, 'https://example.com/a', '2026-12-05', ?, 1, ?)",
                         (f"s{i}", path, f"k{i}", f"标题{i}", world["ids"]["A"], st))
            _write(pathlib.Path(world["lib"].vault_root) / path, "x")
    finally:
        conn.close()
    assert _post(world, "B", clip, "剪藏也能推荐").status_code == 200
    assert _post(world, "B", "Spark/广场/2026-12/草稿.md").status_code == 404
    assert _post(world, "B", "Spark/广场/2026-12/隐藏.md").status_code == 404
    it = _square(world).get_json()["items"][0]
    assert it["path"] == clip and it["kind"] == "clip" and it["source"] == "https://example.com/a"
    assert it["title"] == "标题0" and it["date"] == "2026-12-05" and it["rec_count"] == 1
    conn = _conn(world)
    try:
        recommend.block_path(conn, clip)                                       # square hide 也把副本标成 hidden
        assert conn.execute("SELECT status FROM square_items WHERE id = 's0'").fetchone()[0] == "hidden"
        recommend.unblock_path(conn, clip)
        assert conn.execute("SELECT status FROM square_items WHERE id = 's0'").fetchone()[0] == "active"
    finally:
        conn.close()


# ---------------------------------------------------------------- 主机命令

def _admin(w, *argv):
    return main(["admin", *argv, "--data-root", str(w["data"])], env={})


def test_主机命令_square和recommend(world, capsys):
    _post(world, "A", E1, "附言甲")
    _post(world, "B", E1, "不当")
    rid = _rec_id(world, "B", E1)
    capsys.readouterr()
    assert _admin(world, "square", "list") == 0
    out = capsys.readouterr().out
    assert E1 in out and "推荐 2" in out
    assert _admin(world, "recommend", "list") == 0
    out = capsys.readouterr().out
    assert rid in out and "不当" in out and "shown" in out
    assert _admin(world, "recommend", "list", "--account", EMAILS["B"]) == 0
    out = capsys.readouterr().out
    assert rid in out and "附言甲" not in out
    assert _admin(world, "recommend", "hide", rid[:8]) == 0
    assert _list(world, "C", E1).get_json()["count"] == 1
    assert _admin(world, "recommend", "list", "--path", E1) == 0
    assert "hidden" in capsys.readouterr().out
    assert _admin(world, "recommend", "unhide", rid) == 0
    assert _list(world, "C", E1).get_json()["count"] == 2
    assert _admin(world, "recommend", "hide", "ffffffff") == 1
    assert _admin(world, "square", "hide", E1) == 0
    assert _post(world, "C", E1).status_code == 409
    capsys.readouterr()
    assert _admin(world, "square", "list") == 0
    assert "整篇隐藏" in capsys.readouterr().out
    assert _admin(world, "square", "unhide", E1) == 0
    assert _post(world, "C", E1).status_code == 200
    conn = _conn(world)
    try:
        acts = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'square.%'"
                                                  " OR action LIKE 'recommend.%' ORDER BY id")]
    finally:
        conn.close()
    assert acts == ["recommend.hide", "recommend.unhide", "square.hide", "square.unhide"]


# ---------------------------------------------------------------- 管理后台

@pytest.fixture
def console(world):
    app = console_app.create_app(str(world["data"]))
    b = Browser(app)
    login(b, ADMIN)
    return b


def _audit(w):
    conn = _conn(w)
    try:
        return [(r["action"], r["actor"], r["target"]) for r in conn.execute(
            "SELECT action, actor, target FROM audit_log WHERE action LIKE 'square.%' OR action LIKE 'recommend.%'"
            " ORDER BY id")]
    finally:
        conn.close()


def test_管理后台_广场页_显示推荐_外来文字转义_没有账号id(world, console):
    _post(world, "A", E1, "<script>alert(1)</script>")
    page = console.get("/square").get_data(as_text=True)
    assert E1 in page and "小王" in page and EMAILS["A"] in page
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    for aid in world["ids"].values():
        assert aid not in page
    assert str(world["data"]) not in page


def test_管理后台_下架一条_整篇隐藏_恢复_都写审计_actor是管理员(world, console):
    _post(world, "A", E1, "甲")
    _post(world, "B", E1, "乙")
    conn = _conn(world)
    try:
        me = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN,)).fetchone()["id"]
    finally:
        conn.close()
    rid = _rec_id(world, "B", E1)
    r = console.post("/recommend/hide", data={"csrf": console.csrf, "rec_id": rid})
    assert r.status_code == 303
    assert _list(world, "C", E1).get_json()["count"] == 1
    assert "已下架" in console.get("/square").get_data(as_text=True)
    r = console.post("/recommend/unhide", data={"csrf": console.csrf, "rec_id": rid})
    assert r.status_code == 303 and _list(world, "C", E1).get_json()["count"] == 2
    r = console.post("/square/hide", data={"csrf": console.csrf, "path": E1})
    assert r.status_code == 303
    assert _post(world, "C", E1).status_code == 409
    page = console.get("/square").get_data(as_text=True)
    assert "已整篇隐藏" in page and E1 in page
    r = console.post("/square/unhide", data={"csrf": console.csrf, "path": E1})
    assert r.status_code == 303 and _post(world, "C", E1).status_code == 200
    assert _audit(world) == [("recommend.hide", me, rid), ("recommend.unhide", me, rid),
                             ("square.hide", me, E1), ("square.unhide", me, E1)]


def test_管理后台_没有这条推荐_404_缺字段_400_库没变(world, console):
    before = _audit(world)
    r = console.post("/recommend/hide", data={"csrf": console.csrf, "rec_id": "a" * 32})
    assert r.status_code == 404
    assert console.post("/recommend/hide", data={"csrf": console.csrf}).status_code == 400
    assert console.post("/square/hide", data={"csrf": console.csrf}).status_code == 400
    assert _audit(world) == before


def test_昵称列在账号页(world, console):
    page = console.get("/accounts").get_data(as_text=True)
    assert "<th>昵称</th>" in page and "小王" in page
