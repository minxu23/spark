"""公共服务器密码的存放：macOS 钥匙串，不落盘、不进命令行参数（M8）。

用 `security -i`：命令从标准输入送进去，所以密码不会出现在 argv（ps 看得到 argv，看不到 stdin）。
密码用 -X 以十六进制写入，引号、反斜杠、空格都不用转义。读取用 find-generic-password -w，输出只在这个函数里，不写日志。
只认可打印的 ASCII 密码（设置页的密码框也只收英文字符）。
runner 可以注入：测试用内存假实现，不碰真钥匙串。
"""
from __future__ import annotations

import re
import subprocess
from typing import Callable, Optional

SERVICE = "Spark Public Server"
NOT_FOUND = 44                      # security 找不到条目时的退出码
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._%+@:\-\[\]]{1,300}$")   # 账号名只用安全字符，放进双引号里不用转义
MAX_PASSWORD = 128


class KeychainError(RuntimeError):
    pass


def valid_password(password) -> str:
    """密码合规返回空串，否则返回原因（给设置页显示）。"""
    if not isinstance(password, str) or not password:
        return "请填密码"
    if len(password) > MAX_PASSWORD:
        return f"密码太长（最多 {MAX_PASSWORD} 个字符）"
    if not password.isascii() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in password):
        return "密码只能用英文字母、数字和英文标点，不能有中文、全角字符或空白控制符"
    return ""


def _security(stdin_text: str) -> tuple[int, str]:
    """真正调 security。argv 永远只有 ["security", "-i"]。"""
    try:
        p = subprocess.run(["security", "-i"], input=stdin_text, capture_output=True, text=True, timeout=20)
    except FileNotFoundError as e:
        raise KeychainError("找不到 security 命令：钥匙串只在 macOS 上可用") from e
    except subprocess.TimeoutExpired as e:
        raise KeychainError("钥匙串没有响应（超过 20 秒）") from e
    return p.returncode, p.stdout


class Keychain:
    """runner(stdin_text) -> (退出码, 标准输出)。keychain：指定钥匙串文件（测试用），空 = 登录钥匙串。"""

    def __init__(self, runner: Optional[Callable[[str], tuple[int, str]]] = None, keychain: str = ""):
        self._run = runner or _security
        self._keychain = keychain

    def _tail(self) -> str:
        if not self._keychain:
            return ""
        if '"' in self._keychain or "\n" in self._keychain or "\\" in self._keychain:
            raise KeychainError("钥匙串文件路径不合规")
        return f' "{self._keychain}"'

    @staticmethod
    def _account(account: str) -> str:
        if not _ACCOUNT_RE.match(account or ""):
            raise KeychainError("钥匙串账号名不合规")
        return account

    def set(self, account: str, password: str) -> None:
        problem = valid_password(password)
        if problem:
            raise KeychainError(problem)
        acct = self._account(account)
        hexed = password.encode("ascii").hex()
        code, _out = self._run(f'add-generic-password -U -s "{SERVICE}" -a "{acct}" -X {hexed}{self._tail()}\n')
        if code != 0:
            raise KeychainError(f"写钥匙串失败（退出码 {code}）")

    def get(self, account: str) -> Optional[str]:
        """没有这一条返回 None。"""
        acct = self._account(account)
        code, out = self._run(f'find-generic-password -s "{SERVICE}" -a "{acct}" -w{self._tail()}\n')
        if code == NOT_FOUND:
            return None
        if code != 0:
            raise KeychainError(f"读钥匙串失败（退出码 {code}）")
        value = out.rstrip("\n")
        return value or None

    def delete(self, account: str) -> bool:
        """删这一条。没有也算成功，返回是否真删了。"""
        acct = self._account(account)
        code, _out = self._run(f'delete-generic-password -s "{SERVICE}" -a "{acct}"{self._tail()}\n')
        if code == 0:
            return True
        if code == NOT_FOUND:
            return False
        raise KeychainError(f"删钥匙串条目失败（退出码 {code}）")


class MemoryKeychain(Keychain):
    """测试和不支持钥匙串的环境用：只在内存里。"""

    def __init__(self):
        self.items: dict[str, str] = {}

    def set(self, account, password):
        problem = valid_password(password)
        if problem:
            raise KeychainError(problem)
        self.items[self._account(account)] = password

    def get(self, account):
        return self.items.get(self._account(account))

    def delete(self, account):
        return self.items.pop(self._account(account), None) is not None
