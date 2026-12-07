"""管理员的两步验证（动态码，RFC 6238）。云端 v0.3 第 d 批，方案 6a.3、6a.5 节。

- 算法：TOTP，HMAC-SHA1，30 秒一个时间片，6 位数字。核对时认前后各一个时间片（手机和主机的钟差一点也能过）。
- 密钥：20 字节随机数。给验证器 App 的是 Base32（不带 = 号）和 otpauth:// 链接，只在 totp-setup 时显示一次。
- 库里存加密后的密钥（accounts.totp_secret_enc）：AES-256-GCM，12 字节随机 nonce，附加数据是账号 id
  （一行的密文搬到别的账号上解不开）。写法 "v1:" + Base64(nonce + 密文)。
- 加密用的钥匙在钥匙文件里（KEY_FILE，主机上 root:spark 0640；/etc/spark 是 root 0700，管理后台经 systemd 的
  LoadCredential 读，spark-admin 经标准输入读）。文件内容：一行 Base64，解出来正好 32 字节。
- 防重放：accounts.totp_last_step 记最后用过的时间片。核对通过以后，调用方在发会话的同一个写事务里用
  claim_step() 把它往前推；不大于它的一律拒绝（两个并发登录用同一个码，只有一个能过）。
- 密钥原文、密文、动态码都不写日志、不进审计。本模块的对象不带 __repr__ 里的密钥。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import struct
import time
import urllib.parse
from typing import Optional

KEY_FILE = "/etc/spark/console-totp.key"
CREDENTIAL_NAME = "console-totp.key"          # systemd LoadCredential 的名字（spark-console.service）
KEY_BYTES = 32
SECRET_BYTES = 20
STEP_SECONDS = 30
DIGITS = 6
WINDOW = 1
ISSUER = "Spark Cloud"
PREFIX = "v1:"
MAX_KEY_FILE_BYTES = 4096

_CODE = re.compile(r"[0-9]{6}")


class TotpKeyError(Exception):
    """钥匙文件读不到、写法不对。消息里不带钥匙内容。"""


class TotpSecretError(Exception):
    """库里的密文解不开（钥匙换了、密文坏了、搬到了别的账号）。"""


# ---------------------------------------------------------------- 钥匙文件

def parse_key(text) -> bytes:
    """钥匙文件的内容 → 32 字节。只认一行 Base64（两头空白去掉）。"""
    if isinstance(text, bytes):
        try:
            text = text.decode("ascii")
        except UnicodeDecodeError:
            raise TotpKeyError("钥匙文件不是一行 Base64") from None
    if not isinstance(text, str):
        raise TotpKeyError("钥匙文件不是一行 Base64")
    raw = text.strip()
    if not raw or "\n" in raw:
        raise TotpKeyError("钥匙文件要正好一行 Base64")
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise TotpKeyError("钥匙文件不是一行 Base64") from None
    if len(key) != KEY_BYTES:
        raise TotpKeyError(f"钥匙文件解出来要正好 {KEY_BYTES} 字节")
    return key


def read_key_file(path: str) -> bytes:
    """读钥匙文件。不在、读不到抛 OSError（调用方写提示）；写法不对抛 TotpKeyError。"""
    with open(path, "rb") as f:
        data = f.read(MAX_KEY_FILE_BYTES + 1)
    if len(data) > MAX_KEY_FILE_BYTES:
        raise TotpKeyError("钥匙文件太大")
    return parse_key(data)


def console_key_path(env=None) -> str:
    """管理后台进程读的钥匙文件：systemd 给了 CREDENTIALS_DIRECTORY 就用其中的 console-totp.key，否则 KEY_FILE。"""
    env = os.environ if env is None else env
    cred = env.get("CREDENTIALS_DIRECTORY", "")
    if cred:
        return os.path.join(cred, CREDENTIAL_NAME)
    return KEY_FILE


# ---------------------------------------------------------------- 加密存放

def _aesgcm(key: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not isinstance(key, bytes) or len(key) != KEY_BYTES:
        raise TotpKeyError(f"钥匙要正好 {KEY_BYTES} 字节")
    return AESGCM(key)


def encrypt_secret(key: bytes, account_id: str, secret: bytes) -> str:
    nonce = secrets.token_bytes(12)
    ct = _aesgcm(key).encrypt(nonce, secret, account_id.encode("utf-8"))
    return PREFIX + base64.b64encode(nonce + ct).decode("ascii")


def decrypt_secret(key: bytes, account_id: str, stored: str) -> bytes:
    from cryptography.exceptions import InvalidTag
    if not isinstance(stored, str) or not stored.startswith(PREFIX):
        raise TotpSecretError("密文写法不对")
    try:
        blob = base64.b64decode(stored[len(PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        raise TotpSecretError("密文写法不对") from None
    if len(blob) < 12 + 16:
        raise TotpSecretError("密文写法不对")
    try:
        return _aesgcm(key).decrypt(blob[:12], blob[12:], account_id.encode("utf-8"))
    except InvalidTag:
        raise TotpSecretError("密文解不开") from None


# ---------------------------------------------------------------- 动态码

def new_secret() -> bytes:
    return secrets.token_bytes(SECRET_BYTES)


def b32(secret: bytes) -> str:
    return base64.b32encode(secret).decode("ascii").rstrip("=")


def otpauth_uri(secret: bytes, email: str) -> str:
    label = urllib.parse.quote(f"{ISSUER}:{email}", safe="@:")
    query = urllib.parse.urlencode({"secret": b32(secret), "issuer": ISSUER, "algorithm": "SHA1",
                                    "digits": DIGITS, "period": STEP_SECONDS})
    return f"otpauth://totp/{label}?{query}"


def step_of(t: float) -> int:
    return int(t) // STEP_SECONDS


def code_at(secret: bytes, step: int, digits: int = DIGITS) -> str:
    """RFC 4226 的 HOTP，计数器是时间片编号。"""
    mac = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    n = struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF
    return str(n % (10 ** digits)).zfill(digits)


def code_shape_ok(code) -> bool:
    """正好 6 个 ASCII 数字（不认全角数字等别的数字字符）。"""
    return isinstance(code, str) and _CODE.fullmatch(code) is not None


def match_step(secret: bytes, code, now: Optional[float] = None) -> Optional[int]:
    """码对得上的时间片编号（当前及前后各 WINDOW 个里找）；对不上返回 None。不管重放，重放由 claim_step 挡。"""
    if not code_shape_ok(code):
        return None
    cur = step_of(time.time() if now is None else now)
    found = None
    for s in range(cur - WINDOW, cur + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, s), code) and found is None:
            found = s
    return found


def claim_step(conn: sqlite3.Connection, account_id: str, stored: str, step: int) -> bool:
    """把最后用过的时间片推到 step。step 不大于已记的，或密文已经换了，返回 False。要在调用方的写事务里调。"""
    cur = conn.execute(
        "UPDATE accounts SET totp_last_step = ? WHERE id = ? AND totp_secret_enc = ?"
        " AND (totp_last_step IS NULL OR totp_last_step < ?)", (int(step), account_id, stored, int(step)))
    return cur.rowcount == 1
