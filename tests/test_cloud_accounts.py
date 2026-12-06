"""cloud/accounts：密码哈希、邀请码、限速、会话、明文不落库（docs/云端第1步方案.md 5.3、5.4 节、第 10 节第 4 批）。

库都建在 tmp_path 里。密码哈希默认用调小的参数（_fast_hash），另有一条用正式参数。
测试里的假密码不打印：断言失败时只报「在不在」，不带值。
"""

import base64
import os
import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import invites, passwords, ratelimit, service, sessions, store  # noqa: E402
from cloud.db import connection  # noqa: E402

PW = "correct horse battery"         # 假密码，只在测试里用
PW2 = "another long passphrase"
T0 = 1_800_000_000
FAST = passwords.Params(n=2 ** 10, r=8, p=1)


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture
def conn(tmp_path):
    c = db.open_db(str(tmp_path))
    yield c
    c.close()


def _account(conn, email="u@example.com", password=PW):
    return service.create_account(conn, email, password)


def _registered(conn, email="u@example.com", password=PW, now=T0):
    inv = invites.create(conn, email, now=now)
    return service.register(conn, inv.code, email, password, "phone", "1.2.3.4", now=now)


# ---------------------------------------------------------------- 密码哈希

def test_密码_同一个密码两次哈希不同_都能核对():
    a = passwords.hash_password(PW)
    b = passwords.hash_password(PW)
    assert a != b
    assert passwords.verify_password(PW, a) and passwords.verify_password(PW, b)
    assert not passwords.verify_password(PW2, a)


def test_密码_哈希串里有算法_参数_盐():
    h = passwords.hash_password(PW)
    scheme, params, salt, key = h.split("$")
    assert scheme == "scrypt"
    assert params == f"n={FAST.n},r={FAST.r},p={FAST.p}"
    assert len(base64.b64decode(salt)) == passwords.SALT_BYTES
    assert len(base64.b64decode(key)) == passwords.KEY_BYTES
    assert PW not in h


def test_密码_正式参数(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 15, r=8, p=1))
    h = passwords.hash_password(PW)
    assert h.startswith("scrypt$n=32768,r=8,p=1$")
    assert passwords.verify_password(PW, h)
    assert not passwords.needs_rehash(h)


def test_密码_参数写进哈希串_以后调高还能核对_并提示重算(monkeypatch):
    old = passwords.hash_password(PW)
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 11, r=8, p=1))
    assert passwords.verify_password(PW, old)
    assert passwords.needs_rehash(old)
    assert not passwords.needs_rehash(passwords.hash_password(PW))


@pytest.mark.parametrize("bad", [
    "", "plain", "scrypt$n=1024,r=8,p=1$$", "bcrypt$x$y$z",
    "scrypt$n=1000,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",      # N 不是 2 的幂
    "scrypt$n=1073741824,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",  # N 太大
    "scrypt$n=16,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",          # N 太小
    "scrypt$n=1024,r=8,p=1$AAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",                         # 盐太短
])
def test_密码_哈希串坏了或参数越界_当核对失败_不去算(bad):
    t = time.monotonic()
    assert passwords.verify_password(PW, bad) is False
    assert passwords.needs_rehash(bad)
    assert time.monotonic() - t < 1


def test_密码_长度要求():
    with pytest.raises(passwords.PasswordPolicyError, match="至少 10"):
        passwords.hash_password("short")
    with pytest.raises(passwords.PasswordPolicyError, match="最多"):
        passwords.hash_password("x" * (passwords.MAX_LENGTH + 1))
    passwords.hash_password("x" * passwords.MIN_LENGTH)


def test_密码_报错消息里不带密码():
    with pytest.raises(passwords.PasswordPolicyError) as e:
        passwords.hash_password("秘密123")
    assert "秘密123" not in str(e.value)


def test_密码_NFC规整_组合字符和预组字符算同一个():
    composed = "café au lait!"
    decomposed = "café au lait!"
    assert composed != decomposed
    assert passwords.verify_password(decomposed, passwords.hash_password(composed))


def test_密码_核对用常量时间比较(monkeypatch):
    calls = []
    real = passwords.hmac.compare_digest
    monkeypatch.setattr(passwords.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    passwords.verify_password(PW, passwords.hash_password(PW))
    assert calls


# ---------------------------------------------------------------- 邀请码

def test_邀请码_能用一次_第二次无效(conn):
    inv = invites.create(conn, "u@example.com", now=T0)
    acc, issued = service.register(conn, inv.code, "u@example.com", PW, "phone", "1.2.3.4", now=T0)
    assert acc["email"] == "u@example.com" and acc["role"] == "user"
    assert sessions.validate(conn, issued.token, now=T0) is not None
    with pytest.raises(service.InviteInvalid) as e:
        service.register(conn, inv.code, "u@example.com", PW2, "phone", "1.2.3.4", now=T0 + 1)
    assert str(e.value) == invites.PUBLIC_MESSAGE
    assert invites.list_all(conn, now=T0)[0]["status"] == "used"


def test_邀请码_过期无效(conn):
    inv = invites.create(conn, "u@example.com", days=7, now=T0)
    with pytest.raises(service.InviteInvalid) as e:
        service.register(conn, inv.code, "u@example.com", PW, now=T0 + 7 * 86400)
    assert e.value.reason == "expired"
    assert store.get(conn, "u@example.com") is None
    service.register(conn, inv.code, "u@example.com", PW, now=T0 + 7 * 86400 - 1)   # 到期前一秒还能用


def test_邀请码_邮箱对不上无效_大小写空白不同算同一个(conn):
    inv = invites.create(conn, "u@example.com", now=T0)
    with pytest.raises(service.InviteInvalid) as e:
        service.register(conn, inv.code, "other@example.com", PW, now=T0)
    assert e.value.reason == "email"
    assert str(e.value) == invites.PUBLIC_MESSAGE      # 对外不说是哪种原因
    assert store.get(conn, "other@example.com") is None
    acc, _ = service.register(conn, inv.code, "  U@Example.COM ", PW, now=T0)
    assert acc["email"] == "u@example.com"


def test_邀请码_不存在_被作废_都无效(conn):
    with pytest.raises(service.InviteInvalid) as e:
        service.register(conn, "没有这个码", "u@example.com", PW, now=T0)
    assert e.value.reason == "unknown"
    inv = invites.create(conn, "u@example.com", now=T0)
    assert invites.revoke(conn, inv.invite_id, now=T0)
    assert not invites.revoke(conn, inv.invite_id, now=T0)
    with pytest.raises(service.InviteInvalid) as e:
        service.register(conn, inv.code, "u@example.com", PW, now=T0)
    assert e.value.reason == "revoked"


def test_邀请码_同一个码两个事务抢着用_只有一个成功(conn, tmp_path):
    inv = invites.create(conn, "u@example.com", now=T0)
    other = db.open_db(str(tmp_path))
    try:
        with db.transaction(conn):
            a1 = store.insert(conn, "u@example.com", "x", now=T0)
            invites.redeem(conn, inv.code, "u@example.com", a1, now=T0)
        with pytest.raises(invites.InviteInvalid):
            with db.transaction(other):
                invites.redeem(other, inv.code, "u@example.com", a1, now=T0)
    finally:
        other.close()


def test_邀请码_redeem只能在事务里调(conn):
    inv = invites.create(conn, "u@example.com", now=T0)
    with pytest.raises(RuntimeError):
        invites.redeem(conn, inv.code, "u@example.com", "x", now=T0)


def test_邀请码_邮箱已有账号时无效_码不被用掉(conn):
    _account(conn)
    inv = invites.create(conn, "u@example.com", now=T0)
    with pytest.raises(service.InviteInvalid):
        service.register(conn, inv.code, "u@example.com", PW, now=T0)
    assert invites.list_all(conn, now=T0)[0]["status"] == "unused"


def test_邀请码_注册失败不留半个账号(conn, monkeypatch):
    inv = invites.create(conn, "u@example.com", now=T0)

    def boom(*a, **k):
        raise RuntimeError("发令牌时出错")
    monkeypatch.setattr(sessions, "issue", boom)
    with pytest.raises(RuntimeError):
        service.register(conn, inv.code, "u@example.com", PW, now=T0)
    assert store.get(conn, "u@example.com") is None
    assert invites.list_all(conn, now=T0)[0]["status"] == "unused"


def test_邀请码_有效天数有范围(conn):
    with pytest.raises(ValueError):
        invites.create(conn, "u@example.com", days=0)
    with pytest.raises(ValueError):
        invites.create(conn, "u@example.com", days=invites.MAX_DAYS + 1)


def test_对象的repr不带原文(conn):
    inv = invites.create(conn, "u@example.com", now=T0)
    assert inv.code not in repr(inv)
    _, issued = service.register(conn, inv.code, "u@example.com", PW, now=T0)
    assert issued.token not in repr(issued) and issued.token not in str(issued)


# ---------------------------------------------------------------- 登录和限速

def test_登录_成功发令牌(conn):
    _account(conn)
    acc, issued = service.login(conn, "U@example.com ", PW, "mac", "1.2.3.4", now=T0)
    assert acc["email"] == "u@example.com"
    s = sessions.validate(conn, issued.token, now=T0)
    assert s.email == "u@example.com" and s.device_name == "mac"
    assert "password_hash" not in acc


def test_登录_邮箱不存在和密码不对_同一种错同一句话(conn, monkeypatch):
    _account(conn)
    dummy = []
    real = passwords.dummy_verify
    monkeypatch.setattr(passwords, "dummy_verify", lambda p: dummy.append(1) or real(p))
    with pytest.raises(service.LoginFailed) as wrong:
        service.login(conn, "u@example.com", PW2, now=T0)
    with pytest.raises(service.LoginFailed) as missing:
        service.login(conn, "nobody@example.com", PW, now=T0)
    with pytest.raises(service.LoginFailed) as bad_email:
        service.login(conn, "不是邮箱", PW, now=T0)
    assert str(wrong.value) == str(missing.value) == str(bad_email.value) == service.LOGIN_FAILED_MESSAGE
    assert len(dummy) == 2      # 邮箱不存在（含格式不对）时也算了一次哈希


def test_限速_15分钟内错5次_第6次稍后再试_密码对了也不行(conn):
    _account(conn)
    for i in range(5):
        with pytest.raises(service.LoginFailed):
            service.login(conn, "u@example.com", PW2, source="1.2.3.4", now=T0 + i)
    with pytest.raises(service.RateLimited) as e:
        service.login(conn, "u@example.com", PW, source="1.2.3.4", now=T0 + 10)
    assert str(e.value) == ratelimit.RETRY_MESSAGE
    assert 0 < e.value.retry_after <= ratelimit.WINDOW_SECONDS
    with pytest.raises(service.RateLimited):          # 换大小写不能绕过
        service.login(conn, " U@EXAMPLE.com", PW, source="1.2.3.4", now=T0 + 11)
    # 别的来源不受影响
    service.login(conn, "u@example.com", PW, source="5.6.7.8", now=T0 + 12)
    # 第一次错误过了 15 分钟，又能试了
    service.login(conn, "u@example.com", PW, source="1.2.3.4", now=T0 + ratelimit.WINDOW_SECONDS + 1)


def test_限速_邮箱不存在也计数(conn):
    for i in range(5):
        with pytest.raises(service.LoginFailed):
            service.login(conn, "nobody@example.com", PW, source="s", now=T0 + i)
    with pytest.raises(service.RateLimited):
        service.login(conn, "nobody@example.com", PW, source="s", now=T0 + 5)


def test_限速_登录成功不计数(conn):
    _account(conn)
    for i in range(10):
        service.login(conn, "u@example.com", PW, source="s", now=T0 + i)
    for i in range(4):
        with pytest.raises(service.LoginFailed):
            service.login(conn, "u@example.com", PW2, source="s", now=T0 + 20 + i)
    service.login(conn, "u@example.com", PW, source="s", now=T0 + 30)


def test_限速_先占后核_并发请求不能都赶在记失败之前(conn):
    key = ratelimit.key("login", "s", "u@example.com")
    ids = [ratelimit.reserve(conn, key, now=T0) for _ in range(5)]   # 5 个请求同时在核对中
    with pytest.raises(ratelimit.RateLimited):
        ratelimit.reserve(conn, key, now=T0)
    ratelimit.release(conn, ids[0])                                  # 其中一个核对成功
    ratelimit.reserve(conn, key, now=T0)


def test_限速_注册时邀请码错5次也稍后再试(conn):
    for i in range(5):
        with pytest.raises(service.InviteInvalid):
            service.register(conn, f"错的码{i}", "u@example.com", PW, source="s", now=T0 + i)
    with pytest.raises(service.RateLimited):
        service.register(conn, "错的码", "u@example.com", PW, source="s", now=T0 + 6)


def test_限速_库里不存原样的来源和邮箱(conn, tmp_path):
    with pytest.raises(service.LoginFailed):
        service.login(conn, "nobody@example.com", PW, source="203.0.113.9", now=T0)
    rows = conn.execute("SELECT key_hash FROM login_attempts").fetchall()
    assert len(rows) == 1 and len(rows[0][0]) == 64
    assert "203.0.113.9" not in rows[0][0] and "nobody" not in rows[0][0]


# ---------------------------------------------------------------- 会话

def test_会话_过期后无效_用一次往后顺延(conn):
    _, issued = _registered(conn)
    ttl = sessions.TTL_SECONDS
    assert sessions.validate(conn, issued.token, now=T0 + ttl - 1) is not None   # 顺延到 T0+2*ttl-1
    assert sessions.validate(conn, issued.token, now=T0 + 2 * ttl - 2) is not None
    assert sessions.validate(conn, issued.token, now=T0 + 4 * ttl) is None


def test_会话_常用也在发放后180天到期(conn):
    _, issued = _registered(conn)
    cap = sessions.API_MAX_SECONDS
    t = T0
    while t < T0 + cap - sessions.TTL_SECONDS:   # 每 30 天用一次，一直顺延
        t += 30 * 24 * 3600
        s = sessions.validate(conn, issued.token, now=t)
        assert s is not None and s.expires_at <= T0 + cap
    assert sessions.validate(conn, issued.token, now=T0 + cap - 1) is not None
    assert sessions.validate(conn, issued.token, now=T0 + cap) is None


def test_会话_不用就过期(conn):
    _, issued = _registered(conn)
    assert sessions.validate(conn, issued.token, now=T0 + sessions.TTL_SECONDS) is None


def test_会话_作废后无效(conn):
    _, issued = _registered(conn)
    s = sessions.validate(conn, issued.token, now=T0)
    assert sessions.revoke(conn, s.session_id, now=T0)
    assert sessions.validate(conn, issued.token, now=T0) is None


def test_会话_账号停用后无效_恢复后旧令牌也不回来(conn):
    _, t1 = _registered(conn)
    _, t2 = service.login(conn, "u@example.com", PW, "mac", now=T0)
    store.set_status(conn, "u@example.com", "disabled", now=T0 + 1)
    assert sessions.validate(conn, t1.token, now=T0 + 2) is None
    assert sessions.validate(conn, t2.token, now=T0 + 2) is None
    with pytest.raises(service.LoginFailed):                      # 停用的账号密码对了也登不进
        service.login(conn, "u@example.com", PW, now=T0 + 3)
    store.set_status(conn, "u@example.com", "active", now=T0 + 4)
    assert sessions.validate(conn, t1.token, now=T0 + 5) is None
    _, t3 = service.login(conn, "u@example.com", PW, now=T0 + 6)
    assert sessions.validate(conn, t3.token, now=T0 + 6) is not None


def test_会话_停用只看账号状态也挡得住(conn):
    # 第二道保险：即使会话没被标作废，账号停用后也无效
    _, issued = _registered(conn)
    conn.execute("UPDATE accounts SET status = 'disabled'")
    assert sessions.validate(conn, issued.token, now=T0) is None


def test_会话_本人改密码后全部旧令牌无效(conn):
    acc, t1 = _registered(conn)
    _, t2 = service.login(conn, "u@example.com", PW, "mac", now=T0)
    n = service.change_password(conn, acc["id"], PW, PW2, now=T0 + 1)
    assert n == 2
    assert sessions.validate(conn, t1.token, now=T0 + 2) is None
    assert sessions.validate(conn, t2.token, now=T0 + 2) is None
    with pytest.raises(service.LoginFailed):
        service.login(conn, "u@example.com", PW, now=T0 + 3)
    _, t3 = service.login(conn, "u@example.com", PW2, now=T0 + 3)
    assert sessions.validate(conn, t3.token, now=T0 + 3) is not None


def test_会话_改密码要旧密码对(conn):
    acc, t1 = _registered(conn)
    with pytest.raises(service.LoginFailed):
        service.change_password(conn, acc["id"], PW2, "brand new password", now=T0 + 1)
    assert sessions.validate(conn, t1.token, now=T0 + 1) is not None


def test_会话_auth_epoch对不上就无效_即使没标作废(conn):
    _, issued = _registered(conn)
    conn.execute("UPDATE accounts SET auth_epoch = auth_epoch + 1")
    assert sessions.validate(conn, issued.token, now=T0) is None


def test_会话_管理员重设密码后旧令牌无效(conn):
    _, t1 = _registered(conn)
    assert service.reset_password(conn, "u@example.com", PW2, now=T0 + 1) == 1
    assert sessions.validate(conn, t1.token, now=T0 + 2) is None
    service.login(conn, "u@example.com", PW2, now=T0 + 2)


def test_会话_管理员作废全部会话(conn):
    _, t1 = _registered(conn)
    assert store.revoke_sessions(conn, "u@example.com", now=T0 + 1) == 1
    assert sessions.validate(conn, t1.token, now=T0 + 2) is None


@pytest.mark.parametrize("token", ["", "x", "a" * 300, None, 123])
def test_会话_乱写的令牌无效(conn, token):
    _registered(conn)
    assert sessions.validate(conn, token, now=T0) is None


def test_会话_令牌改一个字符就无效(conn):
    _, issued = _registered(conn)
    t = issued.token
    tampered = t[:-1] + ("A" if t[-1] != "A" else "B")
    assert sessions.validate(conn, tampered, now=T0) is None


def test_会话_令牌是256位随机数(conn):
    _, issued = _registered(conn)
    assert len(base64.urlsafe_b64decode(issued.token + "=")) == 32


def test_登录_核对密码后密码被换了_不发令牌(conn, monkeypatch):
    _account(conn)
    real = passwords.verify_password

    def verify_then_reset(password, stored):
        ok = real(password, stored)
        monkeypatch.setattr(passwords, "verify_password", real)
        service.reset_password(conn, "u@example.com", PW2, now=T0)     # 别人在这时重设了密码
        return ok
    monkeypatch.setattr(passwords, "verify_password", verify_then_reset)
    with pytest.raises(service.LoginFailed):
        service.login(conn, "u@example.com", PW, now=T0)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_登录_老参数的哈希在登录成功时重算(conn, monkeypatch):
    _account(conn)
    old = store.get_row(conn, "u@example.com")["password_hash"]
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 11, r=8, p=1))
    service.login(conn, "u@example.com", PW, now=T0)
    new = store.get_row(conn, "u@example.com")["password_hash"]
    assert new != old and new.startswith("scrypt$n=2048,")
    service.login(conn, "u@example.com", PW, now=T0 + 1)


# ---------------------------------------------------------------- 明文不落库

def _db_bytes(data_root) -> bytes:
    path = connection.db_path(str(data_root))
    out = b""
    for p in (path, path + "-wal", path + "-shm"):
        if os.path.exists(p):
            with open(p, "rb") as f:
                out += f.read()
    return out


def test_库文件里搜不到密码_令牌_邀请码的原文(tmp_path):
    c = db.open_db(str(tmp_path))
    secrets_seen = []
    try:
        inv = invites.create(c, "u@example.com", now=T0)
        secrets_seen.append(inv.code)
        acc, t1 = service.register(c, inv.code, "u@example.com", PW, "phone", "s", now=T0)
        secrets_seen += [PW, t1.token]
        _, t2 = service.login(c, "u@example.com", PW, "mac", "s", now=T0 + 1)
        secrets_seen.append(t2.token)
        with pytest.raises(service.LoginFailed):
            service.login(c, "u@example.com", "wrong but long password", "mac", "s", now=T0 + 2)
        secrets_seen.append("wrong but long password")
        service.change_password(c, acc["id"], PW, PW2, now=T0 + 3)
        secrets_seen.append(PW2)
        service.reset_password(c, "u@example.com", "admin chosen password", now=T0 + 4)
        secrets_seen.append("admin chosen password")
        admin = service.create_account(c, "admin@example.com", "admins own password", role="admin")
        secrets_seen.append("admins own password")
        inv2 = invites.create(c, "v@example.com", now=T0)
        secrets_seen.append(inv2.code)
        assert admin["role"] == "admin"
        blob = _db_bytes(tmp_path)          # 连接开着：WAL 里的也算上
        found = [i for i, s in enumerate(secrets_seen) if s.encode("utf-8") in blob]
        assert found == [], f"第 {found} 个秘密值出现在库文件里"
        # 审计表里也没有
        audit = " ".join(" ".join(str(x) for x in r) for r in c.execute("SELECT * FROM audit_log"))
        assert not [i for i, s in enumerate(secrets_seen) if s in audit]
    finally:
        c.close()
    blob = _db_bytes(tmp_path)              # 关库（WAL 并回主文件）以后再查一遍
    assert not [i for i, s in enumerate(secrets_seen) if s.encode("utf-8") in blob]


def test_令牌和邀请码_库里存的是SHA256(conn):
    inv = invites.create(conn, "u@example.com", now=T0)
    _, issued = service.register(conn, inv.code, "u@example.com", PW, now=T0)
    import hashlib
    assert conn.execute("SELECT code_hash FROM invites").fetchone()[0] == hashlib.sha256(inv.code.encode()).hexdigest()
    assert conn.execute("SELECT token_hash FROM sessions").fetchone()[0] == \
        hashlib.sha256(issued.token.encode()).hexdigest()


# ---------------------------------------------------------------- 账号表

def test_账号_邮箱不分大小写唯一(conn):
    _account(conn, "u@example.com")
    with pytest.raises(store.AccountExists):
        _account(conn, "U@Example.com")


def test_账号_列表不带密码哈希(conn):
    _account(conn)
    rows = store.list_all(conn)
    assert len(rows) == 1 and "password_hash" not in rows[0]


@pytest.mark.parametrize("bad", ["", "no-at", "a@b", "a b@example.com", "a@@example.com", "x" * 250 + "@e.com"])
def test_账号_邮箱格式不对(conn, bad):
    with pytest.raises(service.EmailError):
        _account(conn, bad)


def test_会话_顺延时等不到写锁_照常放行(conn, tmp_path):
    _, issued = _registered(conn)
    holder = db.open_db(str(tmp_path))
    conn.execute("PRAGMA busy_timeout = 50")
    try:
        holder.execute("BEGIN IMMEDIATE")          # 别的进程长时间占着写锁
        s = sessions.validate(conn, issued.token, now=T0 + sessions.TOUCH_EVERY + 1)
        assert s is not None and s.expires_at == T0 + sessions.TTL_SECONDS   # 没顺延
        holder.execute("ROLLBACK")
    finally:
        holder.close()


def test_会话_顺延时发现刚被作废_不放行(conn, monkeypatch):
    _, issued = _registered(conn)
    sid = conn.execute("SELECT id FROM sessions").fetchone()[0]
    real = sessions.transaction

    def revoke_first(c):
        c.execute("UPDATE sessions SET revoked_at = 1 WHERE id = ?", (sid,))
        return real(c)
    monkeypatch.setattr(sessions, "transaction", revoke_first)
    assert sessions.validate(conn, issued.token, now=T0 + sessions.TOUCH_EVERY + 1) is None


def test_登录成功_限速记录和令牌在同一个事务里删和发(conn):
    _account(conn)
    service.login(conn, "u@example.com", PW, source="s", now=T0)
    assert conn.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == 0


def test_登录_核对密码之后账号被改成管理员_事务内复核拒绝_不生成会话(conn, monkeypatch):
    _account(conn)
    real = service._verify_or_fail

    def verify_then_promote(row, password):
        real(row, password)                                   # 核对通过：这时它还是普通用户
        conn.execute("UPDATE accounts SET role = 'admin' WHERE id = ?", (row["id"],))   # 核对之后、进事务之前被改成管理员
    monkeypatch.setattr(service, "_verify_or_fail", verify_then_promote)
    with pytest.raises(service.LoginFailed):
        service.login(conn, "u@example.com", PW, "phone", "1.2.3.4")
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
