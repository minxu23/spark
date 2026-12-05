"""发邮件那一批：忘记密码（验证码）、发信进程 mailer、cloud.json 的 mail 段、告警行。

- 不碰真实网络、真实 SMTP：smtplib 换成假的（Python 3.15 没有 smtpd）。
- 数据都在 tmp_path 里，不碰 ~/.spark 和真实笔记库。密码哈希用调小的参数。
- 测试里的验证码、密码都是假的。
"""

import datetime as _dt
import io
import json
import os
import pathlib
import re
import ssl
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import alerts, config, db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import passwords, ratelimit, resets, service, sessions, store  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.mailer import main as mailer_main  # noqa: E402
from cloud.mailer import smtp  # noqa: E402
from cloud.public import spend_store  # noqa: E402
from cloud.worker import scheduler, spend  # noqa: E402

DOMAIN = "spark.example.com"
USER = "u@example.com"
DISABLED = "off@example.com"
ADMIN = "boss@example.com"
NOBODY = "nobody@example.com"
PW = "correct horse battery"           # 假密码
NEW_PW = "brand new passphrase"
FAST = passwords.Params(n=2 ** 10, r=8, p=1)
T0 = 1_800_000_000
FIXED_CODE = "73915062"                 # 假验证码
MAIL = config.MailConfig(enabled=True, host="smtp.example.net", port=587, security="starttls",
                         username="apikey", from_addr="noreply@example.net", from_name="Spark Cloud")


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture
def root(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, USER, PW)
    service.create_account(conn, DISABLED, PW)
    service.create_account(conn, ADMIN, PW, role="admin")
    store.set_status(conn, DISABLED, "disabled")
    conn.close()
    return data


@pytest.fixture
def conn(root):
    c = db.open_db(str(root))
    yield c
    c.close()


def _rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM password_resets ORDER BY rowid")]


class FakeSend:
    """smtp.send 的替身：记下每一封；fail 为真时抛 MailError。"""

    def __init__(self):
        self.sent = []
        self.fail = False

    def __call__(self, cfg, password, to_addr, subject, body):
        if self.fail:
            raise smtp.MailError("SMTPServerDisconnected")
        self.sent.append({"to": to_addr, "subject": subject, "body": body, "password": password})


def _mailer(root, send, logs, clock, code=None, alert_stream=None):
    kw = {"make_code": (lambda: code)} if code else {}
    return mailer_main.Mailer(str(root), MAIL, mailer_main.SmtpSecret("smtp-secret-x1"), send=send,
                              log=logs.append, clock=lambda: clock["now"], alert_stream=alert_stream, **kw)


def _send_code(root, conn, email=USER, at=T0, code=FIXED_CODE):
    """提一个请求并让 mailer 发出去，返回发出的那封。"""
    resets.request(conn, email, source=f"src-{at}", now=at)
    send, logs, clock = FakeSend(), [], {"now": at}
    assert _mailer(root, send, logs, clock, code=code).run_once() == 1
    return send.sent[-1]


# ---------------------------------------------------------------- 接口：忘记密码

class Client:
    def __init__(self, app):
        self.c = app.test_client()

    def post(self, path, body, remote="127.0.0.1"):
        return self.c.post(path, json=body, headers={"Host": DOMAIN}, environ_base={"REMOTE_ADDR": remote})


@pytest.fixture
def client(root):
    return Client(api_app.create_app(str(root), DOMAIN, mail_enabled=True))


FORGOT = "/api/v1/auth/password/forgot"
RESET = "/api/v1/auth/password/reset"


def test_忘记密码_账号不存在_停用_管理员_返回跟正常一样_只给普通用户记请求(client, conn):
    replies = {}
    for i, email in enumerate((USER, NOBODY, DISABLED, ADMIN)):
        r = client.post(FORGOT, {"email": email}, remote=f"10.0.0.{i + 1}")
        replies[email] = (r.status_code, r.get_data())
    assert len(set(replies.values())) == 1, replies
    status, data = replies[USER]
    assert status == 202
    assert json.loads(data) == {"ok": True, "message": resets.FORGOT_MESSAGE}
    rows = _rows(conn)
    acct = store.get(conn, USER)["id"]
    assert [(r["account_id"], r["status"]) for r in rows] == [(acct, "pending")]
    # 接口进程不生成验证码：库里没有任何能用的码
    assert all(r["code_hash"] is None and r["code_salt"] is None for r in rows)


def test_忘记密码_mailer也不给停用和管理员发(root, conn):
    for email in (NOBODY, DISABLED, ADMIN):
        assert resets.request(conn, email, source="s", now=T0) is False
    send = FakeSend()
    assert _mailer(root, send, [], {"now": T0}).run_once() == 0
    assert send.sent == [] and _rows(conn) == []


def test_忘记密码_同一邮箱一天5次_同一来源一小时20次(client, conn):
    for i in range(resets.FORGOT_EMAIL_LIMIT):
        assert client.post(FORGOT, {"email": NOBODY}, remote=f"10.1.0.{i}").status_code == 202
    r = client.post(FORGOT, {"email": NOBODY}, remote="10.1.0.99")
    assert r.status_code == 429 and r.get_json()["error"]["code"] == "rate_limited" and "Retry-After" in r.headers
    # 不存在的邮箱和存在的邮箱一样被限：429 不透露账号在不在
    for i in range(resets.FORGOT_EMAIL_LIMIT):
        client.post(FORGOT, {"email": USER}, remote=f"10.2.0.{i}")
    assert client.post(FORGOT, {"email": USER}, remote="10.2.0.99").status_code == 429
    # 同一来源换着邮箱
    codes = [client.post(FORGOT, {"email": f"x{i}@example.com"}, remote="10.3.0.1").status_code
             for i in range(resets.FORGOT_SOURCE_LIMIT + 1)]
    assert codes[:-1] == [202] * resets.FORGOT_SOURCE_LIMIT and codes[-1] == 429


def test_忘记密码_没开发信_回那句固定的话_不查账号不写库(root, conn):
    c = Client(api_app.create_app(str(root), DOMAIN))          # mail_enabled 默认是假
    for email in (USER, NOBODY):
        r = c.post(FORGOT, {"email": email})
        assert r.status_code == 503
        assert r.get_json() == {"error": {"code": "reset_unavailable", "message": "现在不能自助找回密码，请联系管理员"}}
    r = c.post(RESET, {"email": USER, "code": "12345678", "new_password": NEW_PW})
    assert r.status_code == 503 and r.get_json()["error"]["message"] == resets.UNAVAILABLE_MESSAGE
    assert _rows(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == 0


def test_忘记密码_两条接口不要令牌_邮箱格式不对回400(client):
    r = client.post(FORGOT, {"email": "not-an-email"})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_email"
    assert client.post(FORGOT, {}).status_code == 400


# ---------------------------------------------------------------- mailer

def test_mailer_库里只有加盐的散列_发信里有码_库和日志里没有(root, conn, capsys):
    resets.request(conn, USER, source="s", now=T0)
    send, logs = FakeSend(), []
    m = _mailer(root, send, logs, {"now": T0}, code=FIXED_CODE)
    assert m.run_once() == 1
    assert len(send.sent) == 1
    mail = send.sent[0]
    assert mail["to"] == USER and FIXED_CODE in mail["body"]
    row = _rows(conn)[0]
    assert row["status"] == "sent" and row["expires_at"] == T0 + resets.CODE_TTL_SECONDS
    assert row["code_hash"] == resets.code_digest(row["code_salt"], FIXED_CODE)
    assert len(row["code_salt"]) == 32 and len(row["code_hash"]) == 64
    dump = "\n".join(conn.iterdump())
    assert FIXED_CODE not in dump
    # 库文件、WAL 原样的字节里也没有
    for f in (root / "db").iterdir():
        if f.is_file():
            assert FIXED_CODE.encode() not in f.read_bytes(), f.name
    out = capsys.readouterr()
    for text in ["\n".join(logs), out.out, out.err]:
        assert FIXED_CODE not in text and USER not in text and "smtp-secret-x1" not in text


def test_mailer_真的验证码是8位数字_每次不一样():
    codes = {resets.new_code() for _ in range(50)}
    assert all(len(c) == resets.CODE_DIGITS and c.isdigit() for c in codes)
    assert len(codes) > 40


def test_mailer_新请求作废旧码(root, conn):
    first = _send_code(root, conn, at=T0, code="11111111")
    assert "11111111" in first["body"]
    resets.request(conn, USER, source="s2", now=T0 + 10)
    send = FakeSend()
    _mailer(root, send, [], {"now": T0 + 10}, code="22222222").run_once()
    rows = _rows(conn)
    assert [r["status"] for r in rows] == ["void", "sent"]
    assert rows[0]["reason"] == "superseded" and rows[0]["code_hash"] is None
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, "11111111", NEW_PW, source="s", now=T0 + 20)
    assert resets.reset_with_code(conn, USER, "22222222", NEW_PW, source="s", now=T0 + 21) >= 0


def test_mailer_两个请求还没发_只发新的那个(root, conn):
    resets.request(conn, USER, source="a", now=T0)
    resets.request(conn, USER, source="b", now=T0 + 1)
    send = FakeSend()
    _mailer(root, send, [], {"now": T0 + 2}).run_once()
    assert len(send.sent) == 1
    assert [r["status"] for r in _rows(conn)] == ["void", "sent"]


def test_mailer_发失败重试_换新码_到次数标失败并打告警行(root, conn):
    resets.request(conn, USER, source="s", now=T0)
    send, logs, clock = FakeSend(), [], {"now": T0}
    send.fail = True
    stream = io.StringIO()
    m = _mailer(root, send, logs, clock, alert_stream=stream)
    hashes = []
    for i in range(resets.MAX_SEND_ATTEMPTS):
        assert m.run_once() == 1
        row = _rows(conn)[0]
        hashes.append(row["code_hash"])
        assert m.run_once() == 0                    # 没到重试时间不再发
        clock["now"] += 400
    row = _rows(conn)[0]
    assert row["status"] == "failed" and row["send_attempts"] == resets.MAX_SEND_ATTEMPTS
    assert hashes == [None] * resets.MAX_SEND_ATTEMPTS   # 发失败的码马上作废
    assert m.run_once() == 0
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1 and lines[0].startswith("SPARK_ALERT kind=mail_failed ")
    assert USER not in stream.getvalue()
    assert sum("标成失败" in x for x in logs) == 1
    assert all("SMTPServerDisconnected" in x for x in logs)


def test_mailer_领到已发满次数的请求_直接标失败_打告警_不再发(root, conn):
    """比如发到一半进程被杀、租约过期后又被领：send_attempts 已到上限，不能再发第 4 封。"""
    resets.request(conn, USER, source="s", now=T0)
    conn.execute("UPDATE password_resets SET send_attempts = ?", (resets.MAX_SEND_ATTEMPTS,))
    send, logs, clock = FakeSend(), [], {"now": T0}
    stream = io.StringIO()
    m = _mailer(root, send, logs, clock, alert_stream=stream)
    assert m.run_once() == 0
    assert send.sent == []
    row = _rows(conn)[0]
    assert row["status"] == "failed" and row["reason"] == "send_failed" and row["code_hash"] is None
    assert row["send_attempts"] == resets.MAX_SEND_ATTEMPTS         # 没有再加一次
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1 and lines[0].startswith("SPARK_ALERT kind=mail_failed ") and USER not in lines[0]
    assert m.run_once() == 0 and len(stream.getvalue().splitlines()) == 1


def test_claim_next_已发满的请求不领_后面的请求照常领(conn):
    resets.request(conn, USER, source="s1", now=T0)
    other = "second@example.com"
    service.create_account(conn, other, PW)
    resets.request(conn, other, source="s2", now=T0 + 1)
    conn.execute("UPDATE password_resets SET send_attempts = ? WHERE rowid = 1", (resets.MAX_SEND_ATTEMPTS + 2,))
    calls = []
    claim = resets.claim_next(conn, T0 + 5, make_code=lambda: FIXED_CODE, on_exhausted=lambda: calls.append(1))
    assert calls == [1] and claim is not None and claim.email == other and claim.attempt == 1
    assert [r["status"] for r in _rows(conn)] == ["failed", "pending"]


def test_claim_next_已发满_没给回调就直接打告警行(conn, capsys):
    resets.request(conn, USER, source="s", now=T0)
    conn.execute("UPDATE password_resets SET send_attempts = ?", (resets.MAX_SEND_ATTEMPTS,))
    assert resets.claim_next(conn, T0 + 1) is None
    assert len(_alert_lines(capsys, "mail_failed")) == 1


def test_mailer_第二次发成功就是sent(root, conn):
    resets.request(conn, USER, source="s", now=T0)
    send, clock = FakeSend(), {"now": T0}
    send.fail = True
    m = _mailer(root, send, [], clock, code=FIXED_CODE)
    m.run_once()
    send.fail = False
    clock["now"] += resets.RETRY_DELAYS[0]
    m.run_once()
    row = _rows(conn)[0]
    assert row["status"] == "sent" and row["send_attempts"] == 2


def test_mailer_失败告警一小时最多一行(root, conn):
    stream = io.StringIO()
    send, clock = FakeSend(), {"now": T0}
    send.fail = True
    m = _mailer(root, send, [], clock, alert_stream=stream)
    for k in range(3):
        resets.request(conn, USER, source=f"s{k}", now=clock["now"])
        for _ in range(resets.MAX_SEND_ATTEMPTS):
            m.run_once()
            clock["now"] += 400
    assert len(stream.getvalue().splitlines()) == 1
    clock["now"] += mailer_main.ALERT_EVERY_SECONDS
    resets.request(conn, USER, source="late", now=clock["now"])
    for _ in range(resets.MAX_SEND_ATTEMPTS):
        m.run_once()
        clock["now"] += 400
    lines = stream.getvalue().splitlines()
    assert len(lines) == 2 and "1 个找回请求" not in lines[1]


def test_mailer_领的时候账号已停用就不发(root, conn):
    resets.request(conn, USER, source="s", now=T0)
    store.set_status(conn, USER, "disabled")
    send = FakeSend()
    _mailer(root, send, [], {"now": T0}).run_once()
    assert send.sent == [] and _rows(conn)[0]["status"] == "void"


def test_mailer_SMTP密码从环境变量读完就删_repr不带值(monkeypatch):
    monkeypatch.setenv(config.ENV_SMTP_PASSWORD, "smtp-secret-x2")
    env = {config.ENV_SMTP_PASSWORD: "smtp-secret-x2", "OTHER": "1"}
    s = mailer_main.take(env)
    assert config.ENV_SMTP_PASSWORD not in os.environ and config.ENV_SMTP_PASSWORD not in env
    assert s.reveal() == "smtp-secret-x2" and "smtp-secret-x2" not in repr(s) + str(s)
    import pickle
    with pytest.raises(TypeError):
        pickle.dumps(s)
    assert not mailer_main.take({})            # 密码可以没有


def test_mailer_要登录却没有密码_拒绝启动(root):
    (root / "cloud.json").write_text(json.dumps({"mail": {"enabled": True, "from_addr": "a@example.net"}}))
    env = {config.ENV_SMTP_HOST: "smtp.example.net", config.ENV_SMTP_USERNAME: "apikey"}
    rc = mailer_main.run(None, config.CloudConfig(data_root=str(root)), env, secret=mailer_main.SmtpSecret(""),
                         install_signals=False)
    assert rc == mailer_main.EXIT_USAGE
    # 不登录（按 IP 授权的服务）就不要密码
    rc = mailer_main.run(type("A", (), {"once": True})(), config.CloudConfig(data_root=str(root)),
                         {config.ENV_SMTP_HOST: "smtp.example.net"},
                         secret=mailer_main.SmtpSecret(""), install_signals=False, send=FakeSend())
    assert rc == mailer_main.EXIT_OK


def test_mailer_命令行_配置写错返回2(root, monkeypatch):
    monkeypatch.delenv(config.ENV_SMTP_PASSWORD, raising=False)
    (root / "cloud.json").write_text(json.dumps({"mail": {"enabled": True, "from_addr": "a@example.net"}}))
    assert main(["mailer", "--data-root", str(root), "--once"],
                env={config.ENV_SMTP_HOST: "smtp.example.net", config.ENV_SMTP_SECURITY: "tls"}) == 2


def test_mailer_没开发信_一趟什么都不做(root, conn):
    resets.request(conn, USER, source="s", now=T0)
    send = FakeSend()
    m = mailer_main.Mailer(str(root), config.MailConfig(), mailer_main.SmtpSecret(""), send=send)
    assert m.run_once() == 0 and send.sent == []


# ---------------------------------------------------------------- 凭验证码重设

def _audits(conn):
    return [dict(r) for r in conn.execute("SELECT actor, action, target FROM audit_log WHERE action = ?",
                                          (resets.AUDIT_ACTION,))]


def test_重设_码对了_改密码_作废全部会话_写审计(root, conn, client):
    acct = store.get(conn, USER)["id"]
    s1 = sessions.issue(conn, acct, "手机")
    s2 = sessions.issue(conn, acct, "电脑")
    _send_code(root, conn, at=T0)
    r = client.post(RESET, {"email": USER, "code": FIXED_CODE[:4] + " " + FIXED_CODE[4:], "new_password": NEW_PW})
    assert r.status_code == 200, r.get_json()
    assert r.get_json() == {"ok": True, "sessions_revoked": 2}
    assert sessions.validate(conn, s1.token) is None and sessions.validate(conn, s2.token) is None
    service.login(conn, USER, NEW_PW)
    with pytest.raises(service.LoginFailed):
        service.login(conn, USER, PW)
    assert _audits(conn) == [{"actor": acct, "action": resets.AUDIT_ACTION, "target": acct}]
    assert _rows(conn)[0]["status"] == "used"


def test_重设_用过的码不能再用(root, conn):
    _send_code(root, conn)
    resets.reset_with_code(conn, USER, FIXED_CODE, NEW_PW, source="s", now=T0 + 5)
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, FIXED_CODE, "yet another passphrase", source="s", now=T0 + 6)
    service.login(conn, USER, NEW_PW)


def test_重设_错到5次作废_对的码也不认了(root, conn, client):
    _send_code(root, conn)
    for i in range(resets.MAX_CODE_ATTEMPTS):
        r = client.post(RESET, {"email": USER, "code": "00000000", "new_password": NEW_PW}, remote=f"10.9.0.{i}")
        assert r.status_code == 400
        assert r.get_json() == {"error": {"code": "code_invalid", "message": "验证码无效"}}
    row = _rows(conn)[0]
    assert row["status"] == "void" and row["reason"] == "too_many_attempts" and row["code_hash"] is None
    r = client.post(RESET, {"email": USER, "code": FIXED_CODE, "new_password": NEW_PW}, remote="10.9.1.1")
    assert r.status_code == 400 and r.get_json()["error"]["message"] == "验证码无效"
    service.login(conn, USER, PW)              # 密码没变


def test_重设_过期作废(root, conn):
    _send_code(root, conn, at=T0)
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, FIXED_CODE, NEW_PW, source="s", now=T0 + resets.CODE_TTL_SECONDS)
    assert _rows(conn)[0]["status"] == "void" and _rows(conn)[0]["reason"] == "expired"
    service.login(conn, USER, PW)


def test_重设_各种不对一律只说验证码无效(root, conn, client):
    _send_code(root, conn)
    bodies = [{"email": NOBODY, "code": FIXED_CODE}, {"email": ADMIN, "code": FIXED_CODE},
              {"email": DISABLED, "code": FIXED_CODE}, {"email": USER, "code": "abc"},
              {"email": "bad-email", "code": FIXED_CODE}]
    replies = set()
    for i, b in enumerate(bodies):
        r = client.post(RESET, dict(b, new_password=NEW_PW), remote=f"10.8.0.{i}")
        replies.add((r.status_code, r.get_data()))
    assert len(replies) == 1 and next(iter(replies))[0] == 400
    # 新密码太短：先报这个，不占验证码的次数
    r = client.post(RESET, {"email": USER, "code": FIXED_CODE, "new_password": "short"})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "weak_password"
    assert _rows(conn)[0]["attempts"] == 1        # 只有上面 "abc" 那一次算错


def test_重设_同一来源加邮箱15分钟5次(root, conn, client):
    for i in range(ratelimit.MAX_FAILURES):
        assert client.post(RESET, {"email": USER, "code": "00000000", "new_password": NEW_PW}).status_code == 400
    assert client.post(RESET, {"email": USER, "code": "00000000", "new_password": NEW_PW}).status_code == 429


def test_重设_按来源限流_换着邮箱请求超过上限回429_不再算scrypt(root, conn, monkeypatch):
    from cloud.api import guard
    app = api_app.create_app(str(root), DOMAIN, mail_enabled=True,
                             source_limiter=guard.SourceLimiter(max_attempts=3))
    cl = Client(app)
    hashed = []
    real = passwords.hash_password
    monkeypatch.setattr(passwords, "hash_password", lambda *a, **k: (hashed.append(1), real(*a, **k))[1])
    codes = []
    for i in range(3):
        r = cl.post(RESET, {"email": f"victim{i}@example.com", "code": "00000000", "new_password": NEW_PW},
                    remote="10.7.0.1")
        codes.append(r.status_code)
    assert codes == [400, 400, 400] and len(hashed) == 3
    for i in range(3, 6):
        r = cl.post(RESET, {"email": f"victim{i}@example.com", "code": "00000000", "new_password": NEW_PW},
                    remote="10.7.0.1")
        assert r.status_code == 429 and r.get_json()["error"]["code"] == "rate_limited" and "Retry-After" in r.headers
    assert len(hashed) == 3                                       # 被限流的请求没算 scrypt
    # 别的来源不受影响
    r = cl.post(RESET, {"email": USER, "code": "00000000", "new_password": NEW_PW}, remote="10.7.0.2")
    assert r.status_code == 400 and len(hashed) == 4


def test_重设_两个请求同时用同一个码_只有一个成功(root, conn):
    _send_code(root, conn)
    barrier = threading.Barrier(2)
    results = []

    def go(i):
        c = db.open_db(str(root))
        try:
            barrier.wait()
            resets.reset_with_code(c, USER, FIXED_CODE, f"concurrent passphrase {i}", source=f"t{i}", now=T0 + 5)
            results.append("ok")
        except resets.CodeInvalid:
            results.append("invalid")
        finally:
            c.close()

    ts = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert sorted(results) == ["invalid", "ok"]
    assert len(_audits(conn)) == 1


# ---------------------------------------------------------------- cloud.json 的 mail 段

def _write_mail(root, mail):
    (root / "cloud.json").write_text(json.dumps({"mail": mail}), encoding="utf-8")


@pytest.mark.parametrize("mail, word", [
    ({"enabled": "yes"}, "enabled"),
    ({"enabled": True}, "from_addr"),
    ({"from_addr": "not-an-address"}, "from_addr"),
    ({"from_name": "a\r\nBcc: x@example.net"}, "from_name"),
    ({"password": "x"}, "密码"),
    ({"smtp_password": "x"}, "密码"),
    ({"tls": True}, "不认识"),
])
def test_配置_mail写错_拒绝(root, mail, word):
    _write_mail(root, mail)
    with pytest.raises(config.ConfigError) as e:
        config.load_mail_file(str(root))
    assert word in str(e.value)


@pytest.mark.parametrize("key, value", [
    ("host", "smtp.example.net"), ("port", 587), ("security", "starttls"), ("username", "apikey"),
    ("host", "evil.example.org"), ("host", ""), ("port", None),
])
def test_配置_cloud_json里写SMTP四项_拒绝_提示改到mailer_conf(root, key, value):
    """spark 用户能改 cloud.json：不能让它决定往哪儿登录。"""
    _write_mail(root, {"enabled": True, "from_addr": "a@example.net", key: value})
    for load in (lambda: config.load_mail_file(str(root)),
                 lambda: config.load_mail(str(root), {config.ENV_SMTP_HOST: "smtp.example.net"})):
        with pytest.raises(config.ConfigError) as e:
            load()
        assert key in str(e.value) and "/etc/spark/mailer.conf" in str(e.value)


@pytest.mark.parametrize("env, word", [
    ({config.ENV_SMTP_SECURITY: "tls"}, "SECURITY"),
    ({config.ENV_SMTP_SECURITY: "STARTTLS"}, "SECURITY"),
    ({config.ENV_SMTP_PORT: "25"}, "587"),
    ({config.ENV_SMTP_PORT: "2525"}, "587"),
    ({config.ENV_SMTP_PORT: "abc"}, "587"),
    ({config.ENV_SMTP_SECURITY: "ssl", config.ENV_SMTP_PORT: "587"}, "465"),
    ({config.ENV_SMTP_SECURITY: "starttls", config.ENV_SMTP_PORT: "465"}, "587"),
    ({config.ENV_SMTP_HOST: "https://smtp.example.net"}, "HOST"),
    ({config.ENV_SMTP_HOST: "192.0.2.1"}, "HOST"),
    ({config.ENV_SMTP_HOST: ""}, "HOST"),
    ({config.ENV_SMTP_USERNAME: "a\r\nb"}, "USERNAME"),
])
def test_配置_mailer_conf的变量写错_拒绝(root, env, word):
    _write_mail(root, {"enabled": True, "from_addr": "a@example.net"})
    base = {config.ENV_SMTP_HOST: "smtp.example.net"}
    full = {**base, **env} if config.ENV_SMTP_HOST not in env else dict(env)
    with pytest.raises(config.ConfigError) as e:
        config.load_mail(str(root), full)
    assert word in str(e.value)


def test_配置_开了发信没有host_拒绝_提示mailer_conf(root):
    _write_mail(root, {"enabled": True, "from_addr": "a@example.net"})
    with pytest.raises(config.ConfigError) as e:
        config.load_mail(str(root), {})
    assert config.ENV_SMTP_HOST in str(e.value) and "/etc/spark/mailer.conf" in str(e.value)


def test_配置_mail没写就是不开_写对了照读(root):
    assert config.load_mail_file(str(root)) == config.MailConfig()
    assert config.load_mail(str(root), {}) == config.MailConfig()
    _write_mail(root, {"enabled": True, "from_addr": "noreply@example.net"})
    f = config.load_mail_file(str(root))
    assert (f.enabled, f.from_addr, f.from_name, f.host) == (True, "noreply@example.net", "Spark Cloud", "")
    m = config.load_mail(str(root), {config.ENV_SMTP_HOST: "smtp.example.net", config.ENV_SMTP_SECURITY: "ssl",
                                     config.ENV_SMTP_USERNAME: "apikey"})
    assert (m.enabled, m.host, m.port, m.security, m.username, m.from_name) == (
        True, "smtp.example.net", 465, "ssl", "apikey", "Spark Cloud")
    m = config.load_mail(str(root), {config.ENV_SMTP_HOST: "smtp.example.net", config.ENV_SMTP_PORT: "587"})
    assert (m.port, m.security, m.login) == (587, "starttls", False)
    # 没开发信时不核对 SMTP 四项（接口进程根本不读它们）
    _write_mail(root, {"enabled": False})
    assert config.load_mail(str(root), {config.ENV_SMTP_SECURITY: "tls"}).enabled is False
    # mail 是认识的项：别的进程读 cloud.json 不报错
    assert config.load_budget(str(root)).warn_percent == config.DEFAULT_BUDGET_WARN_PERCENT


def test_配置_接口进程_mail写错拒绝启动(root):
    from cloud.api import server
    _write_mail(root, {"enabled": True, "from_addr": "a@example.net", "host": "smtp.example.net"})
    rc = server.run(config.CloudConfig(data_root=str(root), domain=DOMAIN, port=0))
    assert rc == 1


def test_配置_mailer_cloud_json里写host_拒绝启动返回2(root):
    _write_mail(root, {"enabled": True, "from_addr": "a@example.net", "host": "smtp.example.net"})
    rc = mailer_main.run(None, config.CloudConfig(data_root=str(root)), {config.ENV_SMTP_HOST: "smtp.example.net"},
                         secret=mailer_main.SmtpSecret(""), install_signals=False)
    assert rc == mailer_main.EXIT_USAGE


# ---------------------------------------------------------------- 通用 SMTP 发信器（假的 smtplib）

class FakeSMTP:
    instances = []
    fail_on = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.calls = []
        FakeSMTP.instances.append(self)

    def _do(self, name, *a):
        self.calls.append((name, a))
        if FakeSMTP.fail_on == name:
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials for u@example.com")

    def ehlo(self):
        self._do("ehlo")

    def starttls(self, context=None):
        self.starttls_context = context
        self._do("starttls")

    def login(self, user, password):
        self._do("login", user, password)

    def send_message(self, msg):
        self.msg = msg
        self._do("send_message")

    def quit(self):
        self._do("quit")


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture
def fake_smtplib(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_on = None
    monkeypatch.setattr(smtp.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtp.smtplib, "SMTP_SSL", FakeSMTPSSL)
    return FakeSMTP


def _verifying(ctx):
    return isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_smtp_587_先STARTTLS校验证书再登录(fake_smtplib):
    smtp.send(MAIL, "pw-x", USER, "主题", "正文 12345678")
    (c,) = fake_smtplib.instances
    assert type(c) is FakeSMTP and (c.host, c.port) == ("smtp.example.net", 587)
    names = [n for n, _ in c.calls]
    assert names == ["ehlo", "starttls", "ehlo", "login", "send_message", "quit"]
    assert _verifying(c.starttls_context)
    assert ("login", ("apikey", "pw-x")) in c.calls
    assert c.msg["To"] == USER and "noreply@example.net" in c.msg["From"]
    assert "12345678" in c.msg.get_content()


def test_smtp_465_用SSL连接_用户名空就不登录(fake_smtplib):
    cfg = config.MailConfig(enabled=True, host="smtp.example.net", port=465, security="ssl",
                            from_addr="noreply@example.net")
    smtp.send(cfg, "", USER, "主题", "正文")
    (c,) = fake_smtplib.instances
    assert type(c) is FakeSMTPSSL and c.port == 465 and _verifying(c.context)
    assert [n for n, _ in c.calls] == ["send_message", "quit"]


def test_smtp_出错只报类名_不带收件人和服务器原话(fake_smtplib):
    fake_smtplib.fail_on = "login"
    with pytest.raises(smtp.MailError) as e:
        smtp.send(MAIL, "pw-x", USER, "主题", "正文")
    assert str(e.value) == "SMTPAuthenticationError"
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_smtp_端口和加密方式对不上_不连(fake_smtplib):
    bad = config.MailConfig(enabled=True, host="smtp.example.net", port=25, security="starttls",
                            from_addr="noreply@example.net")
    with pytest.raises(smtp.MailError):
        smtp.send(bad, "", USER, "主题", "正文")
    assert fake_smtplib.instances == []


# ---------------------------------------------------------------- 告警行

@pytest.mark.parametrize("kind", alerts.KINDS)
def test_告警行_格式固定(kind):
    s = io.StringIO()
    out = alerts.emit(kind, "说明\n第二行\x00", stream=s)
    assert out == f"SPARK_ALERT kind={kind} 说明 第二行"
    assert s.getvalue() == out + "\n"
    assert out.startswith("SPARK_ALERT kind=") and "\n" not in out


def test_告警行_种类不认识就报错():
    with pytest.raises(ValueError):
        alerts.line("anything", "x")


M = config.MICROS_PER_USD


def _ts(y, mo, d, h=12):
    return int(_dt.datetime(y, mo, d, h, tzinfo=_dt.timezone.utc).timestamp())


def _alert_lines(capsys, kind):
    return [x for x in capsys.readouterr().err.splitlines() if x.startswith(f"SPARK_ALERT kind={kind} ")]


def test_告警_预算提醒和暂停_同一个月各只打一次(conn, capsys):
    budget = config.BudgetConfig(budget_micros=100 * M, warn_percent=80)
    t = _ts(2026, 12, 10)
    spend_store.record_snapshot(conn, 85 * M, 85 * M, now=t)
    spend.gate(conn, budget, log=lambda m: None, now=t)
    spend.gate(conn, budget, log=lambda m: None, now=t + 60)
    err = capsys.readouterr().err
    assert len([x for x in err.splitlines() if x.startswith("SPARK_ALERT kind=budget_warn ")]) == 1
    spend_store.record_snapshot(conn, 100 * M, 100 * M, now=t + 120)
    spend.gate(conn, budget, log=lambda m: None, now=t + 120)            # 停
    spend.gate(conn, config.BudgetConfig(budget_micros=200 * M, warn_percent=95),
               log=lambda m: None, now=t + 180)                          # 调高上限：恢复
    spend.gate(conn, budget, log=lambda m: None, now=t + 240)            # 又停
    assert len(_alert_lines(capsys, "budget_pause")) == 1
    # 下个月重新算
    n = _ts(2027, 1, 5)
    spend_store.record_snapshot(conn, 300 * M, 100 * M, now=n)
    spend.gate(conn, budget, log=lambda m: None, now=n)
    err = capsys.readouterr().err
    assert "kind=budget_pause" in err and "kind=budget_warn" in err


class _Usage:
    def __init__(self, total, used):
        self.total, self.used, self.free = total, used, total - used


def _worker(root):
    from cloud.processing import policy
    pol = policy.build(model="m", env={policy.ENV_OPENROUTER_KEY: "k", policy.ENV_ASR_KEY: "a"})
    return scheduler.Worker(scheduler.Settings(data_root=str(root), policy=pol, max_items=1, check_interval=60))


def test_告警_磁盘超过90_一天最多一次_重启也不重打(root, conn, capsys):
    w = _worker(root)
    assert w.check_disk(conn, usage=lambda p: _Usage(100, 90), today="2026-12-05") == 90
    assert _alert_lines(capsys, "disk_full") == []                     # 正好 90% 不告警
    for _ in range(3):
        w.check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-05")
    _worker(root).check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-05")
    assert len(_alert_lines(capsys, "disk_full")) == 1
    w.check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-06")
    lines = _alert_lines(capsys, "disk_full")
    assert len(lines) == 1 and "95%" in lines[0]


def test_告警_磁盘_写库失败_告警照样打出来_当天靠进程内标记去重(root, conn, capsys, monkeypatch):
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(scheduler.admin_requests, "beat", boom)
    w = _worker(root)
    for _ in range(3):
        assert w.check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-05") == 95
    assert len(_alert_lines(capsys, "disk_full")) == 1            # 打出来了，同一天只一次
    w.check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-06")
    assert len(_alert_lines(capsys, "disk_full")) == 1            # 第二天又打一次


def test_告警_磁盘_读标记也失败_照样打出来(root, conn, capsys, monkeypatch):
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.DatabaseError("disk image is malformed")

    monkeypatch.setattr(scheduler.admin_requests, "worker_state", boom)
    monkeypatch.setattr(scheduler.admin_requests, "beat", boom)
    w = _worker(root)
    w.check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-05")
    w.check_disk(conn, usage=lambda p: _Usage(1000, 950), today="2026-12-05")
    assert len(_alert_lines(capsys, "disk_full")) == 1


def test_心跳_每小时一行_行首没有前缀(root, capsys):
    w = _worker(root)
    assert w.heartbeat(now=1000.0) is True                          # 第一次马上打
    assert w.heartbeat(now=1000.0 + 3599) is False
    assert w.heartbeat(now=1000.0 + 3600) is True
    assert w.heartbeat(now=1000.0 + 3601) is False
    lines = [x for x in capsys.readouterr().err.splitlines() if "SPARK_HEARTBEAT" in x]
    assert lines == ["SPARK_HEARTBEAT worker"] * 2
    assert alerts.heartbeat(io.StringIO()) == "SPARK_HEARTBEAT worker"


def test_心跳_run_forever里每小时打一次_停下就退出(root, capsys, monkeypatch):
    w = _worker(root)
    monkeypatch.setattr(w, "run_once", lambda **k: [])
    waits = []

    def sleep(secs):
        waits.append(secs)
        return len(waits) >= 3                                    # 第 3 次等待时说该停了

    assert w.run_forever(sleep=sleep) == 0
    assert capsys.readouterr().err.count("SPARK_HEARTBEAT worker\n") == 1     # 这几秒里只打一行


def test_worker和mailer的普通日志行行首是时间_对不上告警过滤条件(root):
    from cloud.worker import main as worker_main
    got = []
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        mailer_main._log("SPARK_ALERT kind=budget_pause 假的")
        worker_main._log("SPARK_ALERT kind=budget_pause 假的")
    for line in buf.getvalue().splitlines():
        got.append(line)
        assert line.startswith("[") and not line.startswith("SPARK_ALERT")
    assert len(got) == 2


def test_告警_同一订阅连着失败到3次打一次(root, conn, capsys):
    from cloud.worker import jobs
    w = _worker(root)
    sub = {"id": "sub-1", "name": "订阅一"}

    def job(status):
        jid = jobs.start(conn, sub_id="sub-1", sub_name="订阅一", kind="track", trigger="schedule")
        jobs.finish(conn, jid, status=status)
        w.check_failures(conn, sub)

    for s in ("failed", "failed", "ok", "failed", "failed"):
        job(s)
    assert _alert_lines(capsys, "job_failures") == []
    job("failed")                                                     # 第 3 次连着失败
    job("failed")                                                     # 第 4 次不再打
    lines = _alert_lines(capsys, "job_failures")
    assert len(lines) == 1 and "订阅一" in lines[0] and "3 次" in lines[0]


# ---------------------------------------------------------------- 导入方向

def test_接口进程不导入smtplib和mailer():
    from tests.test_cloud_boundary import _py, _rel, hits
    bad = {_rel(p): h for p in _py(ROOT / "cloud" / "api") + [ROOT / "cloud" / "accounts" / "resets.py"]
           if (h := hits(p, ("smtplib", "cloud.mailer", "email")))}
    assert bad == {}, bad


# ---------------------------------------------------------------- 补的缺口：改密码成功后作废别的码、发码后账号不合格

def test_重设_连发两次码_用第二个成功_再用第一个报CodeInvalid(root, conn):
    first = _send_code(root, conn, at=T0, code="11111111")
    second = _send_code(root, conn, at=T0 + 10, code="22222222")
    assert "11111111" in first["body"] and "22222222" in second["body"]
    assert [r["status"] for r in _rows(conn)] == ["void", "sent"]
    # 正常流程里发第二个码时，第一个已经作废；这里把第一个改回「已发出」，模拟两个码同时有效
    # （比如以后有人改了 claim_next）：改密码成功以后，别的码必须一起作废，不能再用
    old = _rows(conn)[0]
    salt = "ab" * 16
    conn.execute("UPDATE password_resets SET status = 'sent', reason = '', finished_at = NULL, code_salt = ?,"
                 " code_hash = ?, expires_at = ? WHERE id = ?",
                 (salt, resets.code_digest(salt, "11111111"), T0 + 900, old["id"]))
    assert [r["status"] for r in _rows(conn)] == ["sent", "sent"]
    assert resets.reset_with_code(conn, USER, "22222222", NEW_PW, source="s", now=T0 + 20) >= 0
    rows = _rows(conn)
    assert [r["status"] for r in rows] == ["void", "used"]
    assert rows[0]["reason"] == "superseded" and rows[0]["code_hash"] is None
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, "11111111", "yet another passphrase", source="s2", now=T0 + 21)
    service.login(conn, USER, NEW_PW)            # 第一个码没能再改密码


def test_重设_成功后还没发出的新请求也作废_mailer不再发(root, conn):
    _send_code(root, conn, at=T0, code="11111111")
    resets.request(conn, USER, source="s3", now=T0 + 5)             # 又申请了一次，还没被 mailer 领
    assert [r["status"] for r in _rows(conn)] == ["sent", "pending"]
    resets.reset_with_code(conn, USER, "11111111", NEW_PW, source="s", now=T0 + 6)
    rows = _rows(conn)
    assert [r["status"] for r in rows] == ["used", "void"] and rows[1]["reason"] == "superseded"
    send = FakeSend()
    assert _mailer(root, send, [], {"now": T0 + 7}).run_once() == 0
    assert send.sent == []


def test_重设_发码后账号停用_报CodeInvalid_码标成作废(root, conn):
    _send_code(root, conn)
    store.set_status(conn, USER, "disabled")
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, FIXED_CODE, NEW_PW, source="s", now=T0 + 5)
    row = _rows(conn)[0]
    assert row["status"] == "void" and row["reason"] == "ineligible"
    assert row["code_hash"] is None and row["code_salt"] is None
    store.set_status(conn, USER, "active")                          # 恢复账号：码也已经作废，不能再用
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, FIXED_CODE, NEW_PW, source="s2", now=T0 + 6)
    service.login(conn, USER, PW)                                   # 密码没变


def test_重设_发码后账号改成管理员_报CodeInvalid_码标成作废(root, conn):
    _send_code(root, conn)
    with conn:
        conn.execute("UPDATE accounts SET role = 'admin' WHERE email = ?", (USER,))
    with pytest.raises(resets.CodeInvalid):
        resets.reset_with_code(conn, USER, FIXED_CODE, NEW_PW, source="s", now=T0 + 5)
    row = _rows(conn)[0]
    assert row["status"] == "void" and row["reason"] == "ineligible"
    assert row["code_hash"] is None and row["code_salt"] is None
    h = conn.execute("SELECT password_hash FROM accounts WHERE email = ?", (USER,)).fetchone()[0]
    assert passwords.verify_password(PW, h)                         # 密码没变（账号已是管理员，service.login 不再放行）


# ---------------------------------------------------------------- 邮件正文里的网页地址（mailer.conf 的 SPARK_CLOUD_PUBLIC_URL）

def _body_for(root, mail):
    c = db.open_db(str(root))
    try:
        resets.request(c, USER, source="s-body", now=T0)
    finally:
        c.close()
    send = FakeSend()
    m = mailer_main.Mailer(str(root), mail, mailer_main.SmtpSecret(""), send=send, log=lambda _m: None,
                           clock=lambda: T0, make_code=lambda: FIXED_CODE)
    assert m.run_once() == 1
    return send.sent[0]["body"]


def test_邮件正文_配了public_url就带网页地址_没配就照旧(root):
    import dataclasses
    with_url = _body_for(root, dataclasses.replace(MAIL, public_url="https://spark.example.com"))
    assert "https://spark.example.com/account/reset\n" in with_url
    assert FIXED_CODE in with_url and "15 分钟内有效" in with_url
    # 地址只出现一次，不带查询串，邮箱、验证码不拼进网址
    assert with_url.count("https://") == 1
    assert not re.search(r"https://\S*[?#=]", with_url)


def test_邮件正文_没配public_url_正文逐字对照(root):
    body = _body_for(root, MAIL)
    assert "http" not in body and "/account/reset" not in body
    assert body == mailer_main.BODY.format(code=FIXED_CODE, minutes=15, page="")
    assert body == ("你的验证码是：73915062\n\n15 分钟内有效，只能用一次。\n"
                    "如果收到多封，以最新一封为准。\n"
                    "在 Spark 的「忘记密码」页面输入这个验证码，再设一个新密码。\n\n"
                    "如果不是你本人要重设密码，不用理会这封邮件，你的密码不会变。\n")
    assert "如果收到多封，以最新一封为准。" in body


@pytest.mark.parametrize("value", [
    "http://spark.example.com", "spark.example.com", "https://", "https://spark.example.com/",
    "https://spark.example.com/account", "https://spark.example.com:8443", "https://spark.example.com?x=1",
    "https://spark.example.com#a", "https://user@spark.example.com", "https://192.168.1.1", "https://localhost",
    "https://Spark.Example.com", "https://spark.example.com.", "https:// spark.example.com", "ftp://spark.example.com",
    "https://spark.example.com\r\nBcc: x@example.net",
])
def test_配置_mailer_conf的PUBLIC_URL写错_mailer拒绝启动(root, value):
    _write_mail(root, {"enabled": True, "from_addr": "noreply@example.net"})
    env = {config.ENV_SMTP_HOST: "smtp.example.net", config.ENV_PUBLIC_URL: value}
    with pytest.raises(config.ConfigError) as e:
        config.load_mail(str(root), env)
    assert config.ENV_PUBLIC_URL in str(e.value)
    rc = mailer_main.run(None, config.CloudConfig(data_root=str(root)), env,
                         secret=mailer_main.SmtpSecret(""), install_signals=False)
    assert rc == mailer_main.EXIT_USAGE


def test_配置_PUBLIC_URL写对了照读_没写和空串一样(root):
    _write_mail(root, {"enabled": True, "from_addr": "noreply@example.net"})
    env = {config.ENV_SMTP_HOST: "smtp.example.net"}
    assert config.load_mail(str(root), dict(env, **{config.ENV_PUBLIC_URL: "https://spark.example.com"})
                            ).public_url == "https://spark.example.com"
    assert config.load_mail(str(root), dict(env, **{config.ENV_PUBLIC_URL: ""})).public_url == ""
    assert config.load_mail(str(root), env).public_url == ""
    # 接口进程读的 load_mail_file 不带它
    assert config.load_mail_file(str(root)).public_url == ""
    # 没开发信时不核对
    _write_mail(root, {"enabled": False})
    assert config.load_mail(str(root), {config.ENV_PUBLIC_URL: "http://bad"}).public_url == ""


def test_配置_cloud_json里写public_url_拒绝_提示改到mailer_conf(root):
    """spark 用户能改 cloud.json：不能让它决定邮件里的网址。接口进程和 mailer 都拒绝启动。"""
    from cloud.api import server
    _write_mail(root, {"enabled": True, "from_addr": "a@example.net", "public_url": "https://spark.example.com"})
    for load in (lambda: config.load_mail_file(str(root)),
                 lambda: config.load_mail(str(root), {config.ENV_SMTP_HOST: "smtp.example.net"})):
        with pytest.raises(config.ConfigError) as e:
            load()
        assert "public_url" in str(e.value) and "/etc/spark/mailer.conf" in str(e.value)
        assert config.ENV_PUBLIC_URL in str(e.value)
    assert server.run(config.CloudConfig(data_root=str(root), domain=DOMAIN, port=0)) == 1
    rc = mailer_main.run(None, config.CloudConfig(data_root=str(root)), {config.ENV_SMTP_HOST: "smtp.example.net"},
                         secret=mailer_main.SmtpSecret(""), install_signals=False)
    assert rc == mailer_main.EXIT_USAGE
