"""M8：公共服务器密码的钥匙串封装。密码不进 argv；真钥匙串往返默认跳过（要用临时钥匙串文件，绝不碰登录钥匙串）。"""
from __future__ import annotations

import os
import subprocess

import pytest

from core import public_keychain as pk
from core.public_keychain import Keychain, KeychainError, MemoryKeychain

PW = 'p@ss "w0rd" \\ x'


class Recorder:
    def __init__(self, code=0, out=""):
        self.calls, self.code, self.out = [], code, out

    def __call__(self, stdin):
        self.calls.append(stdin)
        return self.code, self.out


def test_写入_密码只在标准输入里_是十六进制_不是明文():
    r = Recorder()
    Keychain(r).set("a@example.com@spark.example.com", PW)
    assert len(r.calls) == 1
    cmd = r.calls[0]
    assert PW not in cmd
    assert PW.encode("ascii").hex() in cmd and "add-generic-password" in cmd and "-X" in cmd
    assert cmd.endswith("\n")


def test_真正调用security_argv里没有密码(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["input"], seen["kw"] = argv, kw.get("input"), kw
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(pk.subprocess, "run", fake_run)
    Keychain().set("a@example.com@spark.example.com", PW)
    assert seen["argv"] == ["security", "-i"]
    assert PW not in " ".join(seen["argv"])
    assert PW.encode().hex() in seen["input"]
    assert "-w" not in seen["argv"]
    # 读取同理：argv 里没有任何东西，命令走标准输入
    monkeypatch.setattr(pk.subprocess, "run", lambda argv, **kw: (seen.update(argv=argv, input=kw["input"]),
                        subprocess.CompletedProcess(argv, 0, stdout=PW + "\n", stderr=""))[1])
    assert Keychain().get("a@example.com@spark.example.com") == PW
    assert seen["argv"] == ["security", "-i"] and "find-generic-password" in seen["input"]


def test_读取_找不到返回None_出错抛错():
    assert Keychain(Recorder(44)).get("a@x.com@h") is None
    with pytest.raises(KeychainError):
        Keychain(Recorder(1)).get("a@x.com@h")
    assert Keychain(Recorder(0, "secret\n")).get("a@x.com@h") == "secret"


def test_删除():
    assert Keychain(Recorder(0)).delete("a@x.com@h") is True
    assert Keychain(Recorder(44)).delete("a@x.com@h") is False
    with pytest.raises(KeychainError):
        Keychain(Recorder(1)).delete("a@x.com@h")


@pytest.mark.parametrize("bad", ["中文密码", "ｐａｓｓ", "a\nb", "a\x00b", "", "x" * 200, "tab\there"])
def test_密码只收可打印ASCII(bad):
    r = Recorder()
    with pytest.raises(KeychainError):
        Keychain(r).set("a@x.com@h", bad)
    assert r.calls == []
    assert pk.valid_password(bad)


@pytest.mark.parametrize("acct", ['a"b', "a b", "a\nb", "a;b", "", "a\\b", "$(x)"])
def test_账号名不合规被拒_防止命令注入(acct):
    r = Recorder()
    with pytest.raises(KeychainError):
        Keychain(r).set(acct, "okpass")
    assert r.calls == []


def test_内存假实现往返():
    m = MemoryKeychain()
    m.set("a@x.com@h", PW)
    assert m.get("a@x.com@h") == PW
    assert m.delete("a@x.com@h") and m.get("a@x.com@h") is None
    with pytest.raises(KeychainError):
        m.set("a@x.com@h", "中文")


@pytest.mark.skipif(not os.environ.get("SPARK_TEST_REAL_KEYCHAIN"), reason="真钥匙串往返：设 SPARK_TEST_REAL_KEYCHAIN=1 才跑（用临时钥匙串文件）")
def test_真钥匙串往返_临时钥匙串文件(tmp_path):
    kc = str(tmp_path / "t.keychain-db")
    subprocess.run(["security", "create-keychain", "-p", "x", kc], check=True)
    try:
        subprocess.run(["security", "unlock-keychain", "-p", "x", kc], check=True)
        k = Keychain(keychain=kc)
        k.set("a@example.com@h", PW)
        assert k.get("a@example.com@h") == PW
        assert k.delete("a@example.com@h") is True
        assert k.get("a@example.com@h") is None
    finally:
        subprocess.run(["security", "delete-keychain", kc])
