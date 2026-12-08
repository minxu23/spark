"""v0.4 第 1 批：新密码只收可打印 ASCII（docs/云端规格/v0.4-密码只收英文字符.md）。
- 拦：注册、改密码、找回密码重设、主机命令 account add / reset-password、网页 /account/reset。
- 不拦：登录（v0.4 以前设的非 ASCII 密码照样能登录，登录后重算旧哈希也不能拦）。
数据都在 tmp_path 里。密码都是假的。哈希参数调小。
"""
import io
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import invites, passwords, resets, service, store  # noqa: E402
from cloud.api import app as api_app  # noqa: E402

DOMAIN = "spark.example.com"
PW = "correct horse battery"            # 假密码
FAST = passwords.Params(n=2 ** 10, r=8, p=1)
SERVER_MSG = "新密码只收英文键盘的字符（字母、数字、符号）。请切到英文输入（ABC）再输。"
WEB_MSG = "密码只收英文键盘的字符（字母、数字、符号）。刚才那个字符没收进去，请切到英文输入（ABC）再输。"

# 中文输入法常混进来的字符：全角字母和空格、中文、中文标点；还有控制字符、DEL、表情、组合符号
BAD = [
    "correct horse batteｒy",          # 全角 r
    "correct horse　battery",      # 全角空格
    "正确的马电池订书钉abc",
    "correct horse battery。",
    "correct\thorse battery",
    "correct horse battery\x7f",
    "correct horse battery\x00",
    "correct horse battery 🐴",
    "café au lait!!",
    "correct horse battery ",     # 不换行空格
]


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture
def conn(tmp_path):
    c = db.open_db(str(tmp_path))
    yield c
    c.close()


def _legacy_account(conn, email, password):
    """模拟 v0.4 以前用非 ASCII 密码建的账号：直接写哈希，绕过新规则。"""
    acct = service.create_account(conn, email, PW)
    conn.execute("UPDATE accounts SET password_hash = ? WHERE id = ?",
                 (passwords.hash_password(password), acct["id"]))
    conn.commit()
    return acct


# ---------------------------------------------------------------- 规则本身

@pytest.mark.parametrize("bad", BAD)
def test_规则_非可打印ASCII一律拒_消息照规格(bad):
    with pytest.raises(passwords.PasswordPolicyError) as e:
        passwords.check_policy(bad)
    assert str(e.value) == SERVER_MSG
    assert bad not in str(e.value)


def test_规则_可打印ASCII全收_空格和波浪号在边界上():
    every = "".join(chr(c) for c in range(0x20, 0x7F))
    passwords.check_policy(every)
    passwords.check_policy(" " * 10)
    passwords.check_policy("~" * 10)


def test_规则_字符和长度都查():
    with pytest.raises(passwords.PasswordPolicyError, match="至少 10"):
        passwords.check_policy("short")
    with pytest.raises(passwords.PasswordPolicyError, match="英文键盘"):
        passwords.check_policy("短")
    with pytest.raises(passwords.PasswordPolicyError, match="文字"):
        passwords.check_policy(None)


def test_规则_不偷偷转半角_也不删字():
    with pytest.raises(passwords.PasswordPolicyError):
        passwords.check_policy("ｃｏｒｒｅｃｔ ｈｏｒｓｅ")


# ---------------------------------------------------------------- 登录不拦

def test_登录_旧的非ASCII密码照样能登录(conn):
    old = "旧密码是中文混英文abc"
    _legacy_account(conn, "old@example.com", old)
    acct, issued = service.login(conn, "old@example.com", old, "phone")
    assert acct["email"] == "old@example.com" and issued.token


def test_登录_旧的非ASCII密码_要重算哈希时也能登录(conn, monkeypatch):
    old = "correct horse batteｒy"
    acct = _legacy_account(conn, "old@example.com", old)
    before = conn.execute("SELECT password_hash FROM accounts WHERE id = ?", (acct["id"],)).fetchone()[0]
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 11, r=8, p=1))
    assert passwords.needs_rehash(before)
    service.login(conn, "old@example.com", old, "phone")
    after = conn.execute("SELECT password_hash FROM accounts WHERE id = ?", (acct["id"],)).fetchone()[0]
    assert after != before and passwords.verify_password(old, after)


# ---------------------------------------------------------------- 各个入口都拦

def test_注册_拒_邀请码不占(conn):
    inv = invites.create(conn, "u@example.com")
    with pytest.raises(passwords.PasswordPolicyError, match="英文键盘"):
        service.register(conn, inv.code, "u@example.com", BAD[0], "phone")
    assert store.get(conn, "u@example.com") is None
    service.register(conn, inv.code, "u@example.com", PW, "phone")


def test_改密码_拒_旧的非ASCII密码可以改成ASCII(conn):
    old = "旧密码是中文混英文abc"
    acct = _legacy_account(conn, "old@example.com", old)
    with pytest.raises(passwords.PasswordPolicyError, match="英文键盘"):
        service.change_password(conn, acct["id"], old, BAD[1])
    service.change_password(conn, acct["id"], old, PW)
    service.login(conn, "old@example.com", PW)


def test_找回密码重设_拒(conn):
    service.create_account(conn, "u@example.com", PW)
    with pytest.raises(passwords.PasswordPolicyError, match="英文键盘"):
        resets.reset_with_code(conn, "u@example.com", "12345678", BAD[2])


def test_主机命令_建账号和重设密码都拒_长度也查(conn):
    with pytest.raises(passwords.PasswordPolicyError, match="英文键盘"):
        service.create_account(conn, "a@example.com", BAD[3])
    with pytest.raises(passwords.PasswordPolicyError, match="至少 10"):
        service.create_account(conn, "a@example.com", "short")
    assert store.get(conn, "a@example.com") is None
    service.create_account(conn, "a@example.com", PW)
    with pytest.raises(passwords.PasswordPolicyError, match="英文键盘"):
        service.reset_password(conn, "a@example.com", BAD[4])
    with pytest.raises(passwords.PasswordPolicyError, match="至少 10"):
        service.reset_password(conn, "a@example.com", "short")
    service.login(conn, "a@example.com", PW)


def test_主机命令行_account_add_和_reset_password_报错退出(tmp_path, monkeypatch, capsys):
    def admin(*argv, stdin):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        return main(["admin", *argv, "--data-root", str(tmp_path)], env={})

    assert admin("account", "add", "a@example.com", "--password-stdin", stdin=BAD[0] + "\n") != 0
    err = capsys.readouterr().err
    assert "英文键盘" in err and BAD[0] not in err
    assert admin("account", "add", "a@example.com", "--password-stdin", stdin=PW + "\n") == 0
    assert admin("account", "reset-password", "a@example.com", "--password-stdin", stdin=BAD[2] + "\n") != 0
    assert "英文键盘" in capsys.readouterr().err


def test_接口_注册回400_weak_password_正文是规格里的话(tmp_path):
    conn = db.open_db(str(tmp_path))
    inv = invites.create(conn, "u@example.com")
    conn.close()
    c = api_app.create_app(str(tmp_path), DOMAIN).test_client()
    r = c.post("/api/v1/auth/register", headers={"Host": DOMAIN},
               json={"invite_code": inv.code, "email": "u@example.com", "password": BAD[0]})
    assert r.status_code == 400
    assert r.get_json()["error"] == {"code": "weak_password", "message": SERVER_MSG}


# ---------------------------------------------------------------- 网页 /account/reset

JS = (ROOT / "cloud" / "web" / "reset" / "reset.js").read_text(encoding="utf-8")
HTML = (ROOT / "cloud" / "web" / "reset" / "index.html").read_text(encoding="utf-8")


def test_网页_提示文字照规格_范围跟服务端一样():
    assert WEB_MSG in JS
    assert "var PRINTABLE_ASCII = /^[\\x20-\\x7e]*$/;" in JS
    assert passwords._PRINTABLE_ASCII.pattern == r"[\x20-\x7e]*"


def test_网页_两个密码框输入时都查_拼字时不查_拼完再查():
    assert '["reset-password", "reset-password2"].forEach' in JS
    assert re.search(r'addEventListener\("input", check\)', JS)
    assert re.search(r'addEventListener\("compositionend"', JS)
    assert "ev.isComposing" in JS


def test_网页_不合要求整段清空_不转半角():
    block = JS[JS.index("function check(ev)"):JS.index('box.addEventListener("input"')]
    assert 'box.value = "";' in block and "TEXT.charset" in block
    assert "replace(" not in JS and "normalize(\"NFKC\")" not in JS


def test_网页_提交前再查一次_在发请求之前():
    submit = JS[JS.index('resetForm.addEventListener("submit"'):]
    assert submit.index("PRINTABLE_ASCII.test(pw)") < submit.index("submit(byId(\"reset-button\")")


def test_网页_说明里写了只用英文键盘():
    assert "只用英文键盘的字母、数字、符号" in HTML
