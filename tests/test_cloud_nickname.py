"""Spark Cloud v0.3 第 b 批：昵称（temp/cloud-v0.4-spec.md 第 3 节、8.3 节）。

核对：长度边界、拒收的字符、保留名、按 nickname_key 查重（唯一索引兜底）、24 小时最多改 3 次、不能清空、
改名后旧名字马上能用、注册带昵称（坏的不占邀请码）、两个注册抢同一个昵称、账号对象里的 nickname、主机命令。
数据根目录都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。假密码不打印。
"""

from __future__ import annotations

import pathlib
import sqlite3
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import invites, nicknames, passwords, service  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from tests.test_cloud_api_catalog import Client, DOMAIN, PW  # noqa: E402

EMAILS = ["a@example.com", "b@example.com", "c@example.com"]


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def world(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    for e in EMAILS:
        service.create_account(conn, e, PW)
    conn.close()
    c = Client(api_app.create_app(str(data), DOMAIN))
    return {"data": data, "c": c, "tok": [c.token(e) for e in EMAILS]}


def _put(c, tok, name):
    return c.call("PUT", "/api/v1/account/nickname", token=tok, body={"nickname": name})


def _code(r):
    return r.get_json()["error"]["code"]


def _conn(data):
    return db.open_db(str(data))


def _nick_of(data, email):
    conn = _conn(data)
    try:
        return conn.execute("SELECT nickname, nickname_key FROM accounts WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------- 规则

def test_不登录_401(world):
    r = world["c"].call("PUT", "/api/v1/account/nickname", body={"nickname": "小王"})
    assert r.status_code == 401


@pytest.mark.parametrize("name, ok", [
    ("王", False), ("小王", True), ("张" * 20, True), ("张" * 21, False),
    ("éé", True),            # NFD 的 éé 按 NFC 数是 2 个，不是 4 个
    ("é", False),                   # NFC 后只有 1 个
    ("  小王  ", True), ("a" + " " * 30 + "b", True),   # 中间连续空白合成一个空格；首尾去掉
    ("1" * 2, False), ("１２３", False), ("12a", True),
    ("a_b-c.d·e", True),
])
def test_长度和数字边界(world, name, ok):
    r = _put(world["c"], world["tok"][0], name)
    assert (r.status_code == 200) == ok, (name, r.status_code)
    if not ok:
        assert _code(r) == "bad_nickname"


@pytest.mark.parametrize("name", [
    "a@b", "小王😀", "小​王", "小王‍", "小‮王", "小⁦王", "小\n王", "小\t王", "小王!", "小王#1",
    "小王<b>", "小/王", "小王\x00", "小王 ",
])
def test_拒收的字符(world, name):
    _reject(world, name)


# Default_Ignorable_Code_Point 里看得见类别（Lo、Mn）的那些：只查 Cf、Cn 挡不住
INVISIBLE = [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180E, 0x180F, 0x3164,
             0xFE00, 0xFE0F, 0xFFA0, 0xE0100, 0xE01EF, 0x00AD, 0x200B, 0xFEFF, 0x2060]


@pytest.mark.parametrize("cp", INVISIBLE, ids=[f"U+{c:04X}" for c in INVISIBLE])
def test_拒收看不见的字符_DefaultIgnorable(world, cp):
    _reject(world, f"小{chr(cp)}王")
    _reject(world, f"小王{chr(cp)}")


@pytest.mark.parametrize("name", ["\u3164\u3164", "admin\u3164", "\u3164小王", "\uffa0\uffa0"])
def test_拒收填充符拼的名字(world, name):
    _reject(world, name)


@pytest.mark.parametrize("name", [
    "\u0301\u0301", "\u0301\u0302\u0303",              # 只有组合符号
    "\u0301ab",                                          # 组合符号打头
    "a\u0301\u0302\u0303\u0304", "Z\u0351\u0352\u0353\u0354a\u0355\u0356\u0357l",   # zalgo：连续 3 个以上
    "..", "··", "._-", " . ",                             # 没有字母和数字
])
def test_拒收乱码(world, name):
    _reject(world, name)


@pytest.mark.parametrize("raw, stored", [
    ("Zoe\u0308", "Zo\u00eb"), ("Rene\u0301", "Ren\u00e9"), ("e\u0301e\u0301", "\u00e9\u00e9"),
    ("a\u0301\u0302", "\u00e1\u0302"),                 # NFC 后 á 加一个组合符号：连续不超过 2 个
    ("\u0928\u093f\u0915", "\u0928\u093f\u0915"),       # 天城文带元音符号
    ("A.B", "A.B"), ("小·王", "小·王"),
])
def test_NFD输入和正常的组合符号能过(world, raw, stored):
    r = _put(world["c"], world["tok"][0], raw)
    assert r.status_code == 200 and r.get_json() == {"nickname": stored}, repr(raw)


def _reject(world, name):
    r = _put(world["c"], world["tok"][0], name)
    assert r.status_code == 400 and _code(r) == "bad_nickname", repr(name)
    assert _nick_of(world["data"], EMAILS[0])["nickname"] is None


@pytest.mark.parametrize("name", ["管理员", "admin", "Admin", "ＡＤＭＩＮ", "administrator", "Spark", "spark cloud",
                                  "SparkCloud", "系统", "System", "官 方", "官方", "ａｄｍｉｎ"])
def test_保留名_含大小写_全角_空格变体(world, name):
    r = _put(world["c"], world["tok"][0], name)
    assert r.status_code == 400 and _code(r) == "bad_nickname", name


@pytest.mark.parametrize("body", [{}, {"nickname": None}, {"nickname": ""}, {"nickname": "  "}, {"nickname": 3},
                                  {"nickname": ["x"]}])
def test_不能清空_缺了也不行(world, body):
    c, tok = world["c"], world["tok"][0]
    assert _put(c, tok, "小王").status_code == 200
    r = c.call("PUT", "/api/v1/account/nickname", token=tok, body=body)
    assert r.status_code == 400 and _code(r) == "bad_nickname"
    assert _nick_of(world["data"], EMAILS[0])["nickname"] == "小王"


def test_请求体不是JSON对象_400(world):
    r = world["c"].call("PUT", "/api/v1/account/nickname", token=world["tok"][0], body=["x"])
    assert r.status_code == 400 and _code(r) == "bad_request"


# ---------------------------------------------------------------- 查重

@pytest.mark.parametrize("first, second", [
    ("张三", "张 三"), ("张三", "张　三"), ("Ａｌｉｃｅ", "alice"), ("Alice", "aLiCe"), ("a b c", "abc"),
    ("ß straße", "SS STRASSE"),
])
def test_查重按nickname_key(world, first, second):
    c, ta, tb = world["c"], world["tok"][0], world["tok"][1]
    assert _put(c, ta, first).status_code == 200
    r = _put(c, tb, second)
    assert r.status_code == 409 and _code(r) == "nickname_taken"
    assert _nick_of(world["data"], EMAILS[1])["nickname"] is None


def test_唯一索引兜底_库里直接写同一个键会被挡(world):
    """变异：去掉 accounts_nickname_key 唯一索引，这条要失败。"""
    assert _put(world["c"], world["tok"][0], "小王").status_code == 200
    conn = _conn(world["data"])
    try:
        key = conn.execute("SELECT nickname_key FROM accounts WHERE email = ?", (EMAILS[0],)).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE accounts SET nickname = ?, nickname_key = ? WHERE email = ?", ("别名", key, EMAILS[1]))
        # 没设昵称的账号（键是 NULL）可以有很多个
        conn.execute("UPDATE accounts SET nickname_key = NULL WHERE email = ?", (EMAILS[2],))
    finally:
        conn.close()


def test_assign_重名抛NicknameTaken_不靠先查(world):
    """两个请求都通过了先查，后到的写入时被唯一索引挡住。"""
    from cloud.db.connection import transaction
    conn = _conn(world["data"])
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM accounts ORDER BY email")]
        text, key = nicknames.normalize("小王")
        with transaction(conn):
            nicknames.assign(conn, ids[0], text, key)
        with pytest.raises(nicknames.NicknameTaken):
            with transaction(conn):
                nicknames.assign(conn, ids[1], text, key)
        assert not conn.in_transaction
    finally:
        conn.close()


def test_自己改成同键的另一种写法_不算次数(world):
    c, tok = world["c"], world["tok"][0]
    assert _put(c, tok, "alice").status_code == 200
    for variant in ("Alice", "ＡＬＩＣＥ", "a l i c e"):
        r = _put(c, tok, variant)
        assert r.status_code == 200 and r.get_json() == {"nickname": "alice"}     # 什么都不改，回现在存的写法
    assert _nick_of(world["data"], EMAILS[0])["nickname"] == "alice"
    conn = _conn(world["data"])
    try:
        assert conn.execute("SELECT COUNT(*) FROM nickname_changes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'account.nickname'").fetchone()[0] == 1
    finally:
        conn.close()


def test_改名后旧名字马上能被别人用(world):
    c = world["c"]
    ta, tb = world["tok"][0], world["tok"][1]
    assert _put(c, ta, "旧名字").status_code == 200
    assert _put(c, ta, "新名字").status_code == 200
    assert _put(c, tb, "旧名字").status_code == 200


# ---------------------------------------------------------------- 24 小时最多改 3 次

def test_滚动24小时最多改3次_第4次429带RetryAfter(world):
    c, tok = world["c"], world["tok"][0]
    for i in range(3):
        assert _put(c, tok, f"名字{i}").status_code == 200
    r = _put(c, tok, "名字9")
    assert r.status_code == 429 and _code(r) == "rate_limited"
    assert 1 <= int(r.headers["Retry-After"]) <= 24 * 3600
    assert _nick_of(world["data"], EMAILS[0])["nickname"] == "名字2"


def test_被拒的不占改名次数(world):
    c, tok = world["c"], world["tok"][0]
    assert _put(c, world["tok"][1], "占着").status_code == 200
    for bad in ("占着", "@@", "x", "占 着"):
        assert _put(c, tok, bad).status_code in (400, 409)
    for i in range(3):
        assert _put(c, tok, f"可用{i}").status_code == 200


def test_窗口滑过后又能改_按每次改名的时刻算(world):
    data = world["data"]
    conn = _conn(data)
    try:
        aid = conn.execute("SELECT id FROM accounts WHERE email = ?", (EMAILS[0],)).fetchone()["id"]
        t0 = 1_700_000_000
        for i in range(3):
            nicknames.change(conn, aid, f"名字{i}", now=t0 + i * 100)
        with pytest.raises(nicknames.NicknameLimited) as e:
            nicknames.change(conn, aid, "名字9", now=t0 + 300)
        assert e.value.retry_after == t0 + 86400 - (t0 + 300)             # 最早那次满 24 小时才放出一个名额
        nicknames.change(conn, aid, "名字9", now=t0 + 86400)               # 最早那次滑出窗口
        with pytest.raises(nicknames.NicknameLimited):
            nicknames.change(conn, aid, "名字8", now=t0 + 86400 + 1)       # 另两次（+100、+200）还在窗口里，加上刚改的
    finally:
        conn.close()


def test_改名写审计_旧名和新名(world):
    c, tok = world["c"], world["tok"][0]
    _put(c, tok, "第一个")
    _put(c, tok, "第二个")
    conn = _conn(world["data"])
    try:
        rows = [r["detail"] for r in conn.execute("SELECT detail FROM audit_log WHERE action = 'account.nickname'"
                                                  " ORDER BY id")]
    finally:
        conn.close()
    assert rows == ["from= to=第一个", "from=第一个 to=第二个"]


# ---------------------------------------------------------------- 账号对象

def test_登录_会话_注册返回的账号都有nickname_没设是null(world):
    c, tok = world["c"], world["tok"][0]
    login = c.call("POST", "/api/v1/auth/login", body={"email": EMAILS[0], "password": PW}).get_json()
    assert "nickname" in login["account"] and login["account"]["nickname"] is None
    assert c.call("GET", "/api/v1/auth/session", token=tok).get_json()["account"]["nickname"] is None
    _put(c, tok, "小王")
    assert c.call("GET", "/api/v1/auth/session", token=tok).get_json()["account"]["nickname"] == "小王"
    login = c.call("POST", "/api/v1/auth/login", body={"email": EMAILS[0], "password": PW}).get_json()
    assert login["account"]["nickname"] == "小王"


# ---------------------------------------------------------------- 注册带昵称

def _invite(data, email):
    conn = _conn(data)
    try:
        return invites.create(conn, email).code
    finally:
        conn.close()


def _register(c, code, email, nickname=None):
    body = {"invite_code": code, "email": email, "password": PW}
    if nickname is not None:
        body["nickname"] = nickname
    return c.call("POST", "/api/v1/auth/register", body=body)


def _invite_unused(data, email):
    conn = _conn(data)
    try:
        return conn.execute("SELECT used_at FROM invites WHERE email = ?", (email,)).fetchone()["used_at"] is None
    finally:
        conn.close()


def test_注册带昵称_成功(world):
    code = _invite(world["data"], "n@example.com")
    r = _register(world["c"], code, "n@example.com", "新同事")
    assert r.status_code == 201 and r.get_json()["account"]["nickname"] == "新同事"


def test_注册带坏昵称_400_邀请码和账号都没动(world):
    code = _invite(world["data"], "n@example.com")
    r = _register(world["c"], code, "n@example.com", "a@b")
    assert r.status_code == 400 and _code(r) == "bad_nickname"
    assert _invite_unused(world["data"], "n@example.com")
    conn = _conn(world["data"])
    try:
        assert conn.execute("SELECT COUNT(*) FROM accounts WHERE email = 'n@example.com'").fetchone()[0] == 0
    finally:
        conn.close()
    assert _register(world["c"], code, "n@example.com", "好名字").status_code == 201     # 邀请码还能用


def test_注册撞昵称_409_邀请码没占(world):
    _put(world["c"], world["tok"][0], "占着的")
    code = _invite(world["data"], "n@example.com")
    r = _register(world["c"], code, "n@example.com", "占 着的")
    assert r.status_code == 409 and _code(r) == "nickname_taken"
    assert _invite_unused(world["data"], "n@example.com")


def test_注册不带昵称_照旧_昵称是null(world):
    code = _invite(world["data"], "n@example.com")
    r = _register(world["c"], code, "n@example.com")
    assert r.status_code == 201 and r.get_json()["account"]["nickname"] is None


def test_两个注册同时抢同一个昵称_一个201一个409_库里只有一个(world):
    data = world["data"]
    codes = {e: _invite(data, e) for e in ("x1@example.com", "x2@example.com")}
    app = api_app.create_app(str(data), DOMAIN)
    results = {}
    barrier = threading.Barrier(2)

    def run(email):
        client = Client(app)
        barrier.wait()
        results[email] = _register(client, codes[email], email, "抢名字").status_code

    threads = [threading.Thread(target=run, args=(e,)) for e in codes]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results.values()) == [201, 409], results
    conn = _conn(data)
    try:
        assert conn.execute("SELECT COUNT(*) FROM accounts WHERE nickname = '抢名字'").fetchone()[0] == 1
        loser = [e for e, s in results.items() if s == 409][0]
        assert conn.execute("SELECT COUNT(*) FROM accounts WHERE email = ?", (loser,)).fetchone()[0] == 0
        assert conn.execute("SELECT used_at FROM invites WHERE email = ?", (loser,)).fetchone()["used_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------- 主机命令

def _admin(data, *argv):
    return main(["admin", *argv, "--data-root", str(data)], env={})


def test_主机命令_set_nickname_账号list显示_写审计_不受三次限制(world, capsys):
    data = world["data"]
    for i in range(5):
        assert _admin(data, "account", "set-nickname", EMAILS[0], f"官派{i}") == 0
    capsys.readouterr()
    assert _admin(data, "account", "list") == 0
    out = capsys.readouterr().out
    assert "官派4" in out
    conn = _conn(data)
    try:
        n = conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'account.nickname_by_admin'"
                         " AND actor = 'admin-cli'").fetchone()[0]
        assert n == 5
    finally:
        conn.close()
    # 规则一样：重名、坏昵称、没有这个账号都失败
    assert _put(world["c"], world["tok"][1], "占用").status_code == 200
    assert _admin(data, "account", "set-nickname", EMAILS[0], "占用") == 1
    assert _admin(data, "account", "set-nickname", EMAILS[0], "a@b") == 1
    assert _admin(data, "account", "set-nickname", "nobody@example.com", "没人") == 1
