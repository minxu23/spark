"""Mac 保险箱：密码框输错后要清空（不清的话框里留着看不见的旧字，再输会接在后面，怎么输都不对；12-06 用户遇到过）。"""
import re
from pathlib import Path

SRC = (Path(__file__).resolve().parent.parent / "apps/macos/Sources/Spark/VaultView.swift").read_text(encoding="utf-8")


def _func(after: str) -> str:
    i = SRC.index(after)
    j = SRC.index("private func submit()", i)
    return SRC[j:SRC.index("\n    }\n", j)]


def test_解锁框不管成败都清空():
    body = _func("struct VaultGate: View")
    assert "await vault.unlock(pw)" in body
    after = body.split("await vault.unlock(pw)", 1)[1]
    assert re.search(r'^\s*password = ""\s*$', after, re.M), "解锁后要无条件清空密码框"
    assert "if vault.isOpen { password = \"\" }" not in body


def test_改密码发到服务端出错后清空现在的密码():
    i = SRC.index("vault.changePassword(old: old, new: new, again: again)")
    block = SRC[i - 400:i + 300]
    assert "else if sent { old = \"\" }" in block
