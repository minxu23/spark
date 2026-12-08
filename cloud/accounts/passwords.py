"""密码哈希和校验（云端第 1 步方案 5.4 节）。

- 算法：标准库 hashlib.scrypt。每个密码一个 16 字节随机盐。
- 哈希串：scrypt$n=<N>,r=<r>,p=<p>$<盐 base64>$<哈希 base64>。参数跟哈希存在一起，
  以后调高 CURRENT 时老哈希照样能核对；needs_rehash() 说明要不要在下次登录成功时重算。
- 核对用 hmac.compare_digest（常量时间）。
- 从库里读出的参数有上下限：参数写坏了或被改大，直接当核对失败，不去算（防止耗尽内存）。
- 同时算的数量有上限（_SLOTS，一个进程 2 个）。scrypt 一次几十 MB 内存。
- 密码先做 Unicode NFC 规整，再按 UTF-8 编码：同一个密码在不同设备上输入，字节一样。
- 新密码只收可打印 ASCII（0x20–0x7E，v0.4 第 1 批）：check_policy、check_charset 拦。
  登录不拦：v0.4 以前设的密码可能带别的字符，照样能登录（verify_password 不看字符范围）。

只用标准库。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import threading
import unicodedata
from dataclasses import dataclass

SCHEME = "scrypt"
MIN_LENGTH = 10
MAX_LENGTH = 1024
SALT_BYTES = 16
KEY_BYTES = 32


@dataclass(frozen=True)
class Params:
    n: int
    r: int
    p: int

    def maxmem(self) -> int:
        return 128 * self.n * self.r * self.p + 32 * 1024 * 1024   # 算法要的内存再留 32 MB 余量


# 正式参数：N=2^15、r=8、p=1，一次约 32 MB 内存（OWASP 给 scrypt 的建议值之一）。
CURRENT = Params(n=2 ** 15, r=8, p=1)

# 从库里读出的参数，超出这个范围就不算。下限防止被改弱的哈希混进来，上限防止耗尽内存。
_MIN_N, _MAX_N = 2 ** 10, 2 ** 20
_MAX_R, _MAX_P = 32, 16
_SLOTS = threading.BoundedSemaphore(2)
_FORMAT = re.compile(r"^scrypt\$n=(\d{1,8}),r=(\d{1,3}),p=(\d{1,3})\$([A-Za-z0-9+/=]{1,128})\$([A-Za-z0-9+/=]{1,128})$")


class PasswordPolicyError(ValueError):
    """密码不合要求。消息里不带密码本身。"""


# 中文输入法会往密码框里混进看不见的全角或中文字符（12-06 保险箱事故）。新密码只收英文键盘能打的字符。
CHARSET_MESSAGE = "新密码只收英文键盘的字符（字母、数字、符号）。请切到英文输入（ABC）再输。"
_PRINTABLE_ASCII = re.compile(r"[\x20-\x7e]*")


def check_charset(password: str) -> None:
    """新密码只收可打印 ASCII（0x20–0x7E）。不合要求抛 PasswordPolicyError。不改写、不转半角。"""
    if not isinstance(password, str):
        raise PasswordPolicyError("密码要是文字")
    if _PRINTABLE_ASCII.fullmatch(password) is None:
        raise PasswordPolicyError(CHARSET_MESSAGE)


def normalize(password: str) -> bytes:
    return unicodedata.normalize("NFC", password).encode("utf-8")


def check_policy(password: str) -> None:
    """新密码的规则：可打印 ASCII，10–1024 个字符。注册、改密码、重设密码、主机命令建账号和重设都先调它。"""
    check_charset(password)
    _check_length(password)


def _check_length(password: str) -> None:
    """只查类型和长度。hash_password 用它：登录成功后重算旧哈希（needs_rehash）时，
    v0.4 以前设的非 ASCII 密码不能因为字符范围被拒（否则这些人登录不上）。"""
    if not isinstance(password, str):
        raise PasswordPolicyError("密码要是文字")
    n = len(unicodedata.normalize("NFC", password))
    if n < MIN_LENGTH:
        raise PasswordPolicyError(f"密码至少 {MIN_LENGTH} 个字符")
    if n > MAX_LENGTH:
        raise PasswordPolicyError(f"密码最多 {MAX_LENGTH} 个字符")


def _scrypt(secret: bytes, salt: bytes, params: Params, dklen: int) -> bytes:
    with _SLOTS:
        return hashlib.scrypt(secret, salt=salt, n=params.n, r=params.r, p=params.p,
                              maxmem=params.maxmem(), dklen=dklen)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str, params: Params | None = None) -> str:
    """算出带盐和参数的哈希串。长度不合要求时抛 PasswordPolicyError。不查字符范围（见 _check_length）；
    新密码的入口要先调 check_policy。"""
    _check_length(password)
    params = params or CURRENT
    salt = secrets.token_bytes(SALT_BYTES)
    key = _scrypt(normalize(password), salt, params, KEY_BYTES)
    return f"{SCHEME}$n={params.n},r={params.r},p={params.p}${_b64(salt)}${_b64(key)}"


def _parse(stored: str):
    """拆哈希串。格式不对、参数越界，返回 None。"""
    if not isinstance(stored, str):
        return None
    m = _FORMAT.match(stored)
    if not m:
        return None
    n, r, p = (int(m.group(i)) for i in (1, 2, 3))
    if not (_MIN_N <= n <= _MAX_N and n & (n - 1) == 0 and 1 <= r <= _MAX_R and 1 <= p <= _MAX_P):
        return None
    try:
        salt = base64.b64decode(m.group(4), validate=True)
        key = base64.b64decode(m.group(5), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not (SALT_BYTES <= len(salt) <= 64 and 16 <= len(key) <= 64):
        return None
    return Params(n, r, p), salt, key


def verify_password(password: str, stored: str) -> bool:
    """密码对得上返回 True。哈希串坏了、密码超长，返回 False（不抛错）。"""
    if not isinstance(password, str) or len(password) > MAX_LENGTH * 4:
        return False
    parsed = _parse(stored)
    if parsed is None:
        return False
    params, salt, key = parsed
    candidate = _scrypt(normalize(password), salt, params, len(key))
    return hmac.compare_digest(candidate, key)


def needs_rehash(stored: str, params: Params | None = None) -> bool:
    """哈希串的参数比现在的弱，或格式认不出，返回 True。"""
    params = params or CURRENT
    parsed = _parse(stored)
    if parsed is None:
        return True
    old = parsed[0]
    return old.n < params.n or old.r < params.r or old.p < params.p


_dummy_lock = threading.Lock()
_dummy: dict = {}


def warm_up() -> None:
    """先把假哈希算好。接口进程启动时调一次，免得第一次「邮箱不存在」要算两次、耗时露馅。"""
    dummy_verify("")


def dummy_verify(password: str) -> None:
    """邮箱不存在时也算一次哈希，让耗时跟密码不对时接近（方案 5.4 节）。结果不用。"""
    key = (CURRENT.n, CURRENT.r, CURRENT.p)
    with _dummy_lock:
        stored = _dummy.get(key)
        if stored is None:
            stored = hash_password(secrets.token_urlsafe(24))
            _dummy.clear()
            _dummy[key] = stored
    verify_password(password if isinstance(password, str) else "", stored)
