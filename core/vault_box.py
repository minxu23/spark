"""保险箱的加密核心：建库、解锁、改密码、文章加解密（方案见 docs/方案-保险箱.md §3）。

只依赖标准库和 cryptography，不导入别的业务模块。放进、取出、接口、界面、索引排除不在这里。

存放：<root>/Spark/保险箱/
  .vault.json        保险箱头（明文 JSON）
  <id>.spark-enc     一篇一个文件，id 是 16 位随机小写十六进制

.vault.json：
  {"version": 1,
   "kdf": {"algorithm": "pbkdf2-sha256", "iterations": 600000, "salt": <b64>},
   "wrapped_key": {"nonce": <b64>, "ciphertext": <b64>, "tag": <b64>}}
  二进制一律标准 base64（带 = 补位）。wrapped_key 能解开就说明密码对，不另存密码哈希。

密钥：
  包密钥 = PBKDF2-HMAC-SHA256(NFC(密码) 的 UTF-8, salt16, iterations, 32)
  wrapped_key = AES-256-GCM(包密钥, nonce12, 数据密钥32, AAD=b"SPKVAULT1")

文章文件体：b"SPKENC1" + nonce12 + 密文 + 标签16
  AES-256-GCM(数据密钥, nonce, 明文, AAD=b"SPKENC1" + file_id 的 UTF-8)

迭代次数：create 默认 600000；create 和 unlock 都拒绝少于 MIN_ITERATIONS（100000）。
测试要用小次数时传 allow_weak_kdf=True（只给测试用，业务代码不要传）。
上限 MAX_ITERATIONS 防止坏文件让解锁卡住。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import tempfile
import unicodedata
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VAULT_DIR = ("Spark", "保险箱")
HEADER_NAME = ".vault.json"
ARTICLE_SUFFIX = ".spark-enc"

VERSION = 1
KDF_NAME = "pbkdf2-sha256"
DEFAULT_ITERATIONS = 600_000
MIN_ITERATIONS = 100_000
MAX_ITERATIONS = 10_000_000

MAGIC = b"SPKENC1"
WRAP_AAD = b"SPKVAULT1"
KEY_LEN = 32
SALT_LEN = 16
NONCE_LEN = 12
TAG_LEN = 16

_FILE_ID_RE = re.compile(r"[0-9a-f]{16}")


class VaultError(Exception):
    """保险箱出错的共同基类。"""


class WrongPassword(VaultError):
    """密码不对（wrapped_key 解不开）。"""


class VaultCorrupt(VaultError):
    """格式坏了、被改动、截断，或 file_id 对不上。"""


class VaultExists(VaultError, FileExistsError):
    """.vault.json 已经存在，create 拒绝覆盖。"""


class VaultMissing(VaultError, FileNotFoundError):
    """还没建保险箱。"""


# ---------- 路径 ----------

def vault_dir(root) -> Path:
    return Path(root).joinpath(*VAULT_DIR)


def header_path(root) -> Path:
    return vault_dir(root) / HEADER_NAME


def article_path(root, file_id: str) -> Path:
    _check_file_id(file_id)
    return vault_dir(root) / (file_id + ARTICLE_SUFFIX)


def new_file_id() -> str:
    """16 位随机小写十六进制。"""
    return secrets.token_hex(8)


def _check_file_id(file_id: str) -> None:
    if not isinstance(file_id, str) or not _FILE_ID_RE.fullmatch(file_id):
        raise ValueError(f"file_id 必须是 16 位小写十六进制：{file_id!r}")


# ---------- 原子写 ----------

def _write_temp(directory: Path, data: bytes) -> str:
    """在目标目录写一个临时文件并 fsync，返回路径。"""
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        _unlink_quiet(tmp)
        raise
    return tmp


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _unlink_quiet(path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _atomic_replace(path: Path, data: bytes) -> None:
    tmp = _write_temp(path.parent, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        _unlink_quiet(tmp)
        raise
    _fsync_dir(path.parent)


def _atomic_create(path: Path, data: bytes) -> None:
    """原子写一个新文件；目标已存在就抛 FileExistsError（用硬链接实现排他）。"""
    tmp = _write_temp(path.parent, data)
    try:
        os.link(tmp, path)
    finally:
        _unlink_quiet(tmp)
    _fsync_dir(path.parent)


# ---------- 密钥 ----------

def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _b64d(s, what: str) -> bytes:
    if not isinstance(s, str):
        raise VaultCorrupt(f".vault.json 的 {what} 不是字符串")
    try:
        return base64.b64decode(s.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as e:
        raise VaultCorrupt(f".vault.json 的 {what} 不是合法 base64") from e


def _check_iterations(n, allow_weak_kdf: bool) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or n < 1 or n > MAX_ITERATIONS:
        raise VaultCorrupt(f"迭代次数不合法：{n!r}")
    if n < MIN_ITERATIONS and not allow_weak_kdf:
        raise VaultCorrupt(f"迭代次数 {n} 少于 {MIN_ITERATIONS}")
    return n


def _password_bytes(password: str) -> bytes:
    if not isinstance(password, str):
        raise TypeError("password 必须是 str")
    return unicodedata.normalize("NFC", password).encode("utf-8")


def _derive(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", _password_bytes(password), salt, iterations, KEY_LEN)


def _wrap_with_nonce(wrapping_key: bytes, data_key: bytes, nonce: bytes) -> dict:
    """用固定 nonce 包数据密钥（测试向量要用；业务里 nonce 一律随机）。"""
    ct = AESGCM(wrapping_key).encrypt(nonce, data_key, WRAP_AAD)
    return {"nonce": _b64e(nonce), "ciphertext": _b64e(ct[:-TAG_LEN]), "tag": _b64e(ct[-TAG_LEN:])}


def _header_with(data_key: bytes, password: str, salt: bytes, iterations: int,
                 wrap_nonce: bytes) -> dict:
    return {
        "version": VERSION,
        "kdf": {"algorithm": KDF_NAME, "iterations": iterations, "salt": _b64e(salt)},
        "wrapped_key": _wrap_with_nonce(_derive(password, salt, iterations), data_key, wrap_nonce),
    }


def _new_header(data_key: bytes, password: str, iterations: int) -> dict:
    return _header_with(data_key, password, secrets.token_bytes(SALT_LEN), iterations,
                        secrets.token_bytes(NONCE_LEN))


def _dump_header(header: dict) -> bytes:
    return (json.dumps(header, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _unwrap_header(header, password: str, allow_weak_kdf: bool) -> bytes:
    """解开保险箱头，返回数据密钥。"""
    if not isinstance(header, dict) or header.get("version") != VERSION:
        raise VaultCorrupt(".vault.json 版本不认识")
    kdf = header.get("kdf")
    wk = header.get("wrapped_key")
    if not isinstance(kdf, dict) or not isinstance(wk, dict):
        raise VaultCorrupt(".vault.json 缺 kdf 或 wrapped_key")
    if kdf.get("algorithm") != KDF_NAME:
        raise VaultCorrupt(f"不认识的 KDF：{kdf.get('algorithm')!r}")
    iterations = _check_iterations(kdf.get("iterations"), allow_weak_kdf)
    salt = _b64d(kdf.get("salt"), "kdf.salt")
    nonce = _b64d(wk.get("nonce"), "wrapped_key.nonce")
    ct = _b64d(wk.get("ciphertext"), "wrapped_key.ciphertext")
    tag = _b64d(wk.get("tag"), "wrapped_key.tag")
    if len(salt) != SALT_LEN or len(nonce) != NONCE_LEN or len(tag) != TAG_LEN \
            or len(ct) != KEY_LEN:
        raise VaultCorrupt(".vault.json 字段长度不对")
    try:
        data_key = AESGCM(_derive(password, salt, iterations)).decrypt(nonce, ct + tag, WRAP_AAD)
    except InvalidTag:
        raise WrongPassword("保险箱密码不对") from None
    return data_key


def _read_header(root):
    path = header_path(root)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise VaultMissing(f"还没有保险箱：{path}") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise VaultCorrupt(".vault.json 不是合法 JSON") from e


def _check_new_password(password: str) -> None:
    if not isinstance(password, str) or not password:
        raise ValueError("保险箱密码不能为空")


# ---------- 保险箱 ----------

def exists(root) -> bool:
    return header_path(root).is_file()


def create(root, password: str, *, iterations: int = DEFAULT_ITERATIONS,
           allow_weak_kdf: bool = False) -> bytes:
    """建保险箱，返回新生成的数据密钥。.vault.json 已存在就抛 VaultExists。

    allow_weak_kdf 只给测试用：允许 iterations 少于 MIN_ITERATIONS。
    """
    _check_new_password(password)
    try:
        _check_iterations(iterations, allow_weak_kdf)
    except VaultCorrupt as e:
        raise ValueError(str(e)) from None
    path = header_path(root)
    if path.exists():
        raise VaultExists(f"保险箱已经存在：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    data_key = secrets.token_bytes(KEY_LEN)
    try:
        _atomic_create(path, _dump_header(_new_header(data_key, password, iterations)))
    except FileExistsError:
        raise VaultExists(f"保险箱已经存在：{path}") from None
    return data_key


def unlock(root, password: str, *, allow_weak_kdf: bool = False) -> bytes:
    """返回数据密钥。密码错抛 WrongPassword，格式坏抛 VaultCorrupt，没建抛 VaultMissing。

    allow_weak_kdf 只给测试用：允许文件里的迭代次数少于 MIN_ITERATIONS。
    """
    return _unwrap_header(_read_header(root), password, allow_weak_kdf)


def change_password(root, old: str, new: str, *, allow_weak_kdf: bool = False) -> None:
    """只重包数据密钥（换新盐、新 nonce，迭代次数沿用文件里的），原子写。文章不动。"""
    _check_new_password(new)
    header = _read_header(root)
    data_key = _unwrap_header(header, old, allow_weak_kdf)
    iterations = header["kdf"]["iterations"]
    new_header = _new_header(data_key, new, iterations)
    if _unwrap_header(new_header, new, allow_weak_kdf) != data_key:  # 写前自查
        raise VaultError("重包数据密钥后核对不一致")
    _atomic_replace(header_path(root), _dump_header(new_header))


# ---------- 文章 ----------

def _check_key(key: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_LEN:
        raise ValueError("数据密钥必须是 32 字节")


def _aad(file_id: str) -> bytes:
    return MAGIC + file_id.encode("utf-8")


def _encrypt_with_nonce(key: bytes, file_id: str, plaintext: bytes, nonce: bytes) -> bytes:
    """用固定 nonce 加密（测试向量要用；业务里走 encrypt，nonce 随机）。"""
    _check_key(key)
    if len(nonce) != NONCE_LEN:
        raise ValueError("nonce 必须是 12 字节")
    return MAGIC + nonce + AESGCM(bytes(key)).encrypt(nonce, bytes(plaintext), _aad(file_id))


def encrypt(key: bytes, file_id: str, plaintext: bytes) -> bytes:
    return _encrypt_with_nonce(key, file_id, plaintext, secrets.token_bytes(NONCE_LEN))


def decrypt(key: bytes, file_id: str, blob: bytes) -> bytes:
    """解开文件体。file_id 对不上、被改动、截断都抛 VaultCorrupt。"""
    _check_key(key)
    blob = bytes(blob)
    if len(blob) < len(MAGIC) + NONCE_LEN + TAG_LEN or not blob.startswith(MAGIC):
        raise VaultCorrupt("加密文件格式不对或被截断")
    nonce = blob[len(MAGIC):len(MAGIC) + NONCE_LEN]
    try:
        return AESGCM(bytes(key)).decrypt(nonce, blob[len(MAGIC) + NONCE_LEN:], _aad(file_id))
    except InvalidTag:
        raise VaultCorrupt(f"加密文件 {file_id} 解不开（被改动、截断或 id 对不上）") from None


def write_article(root, key: bytes, plaintext: bytes) -> str:
    """加密写 <id>.spark-enc（原子写），读回解密逐字节核对，返回 file_id。

    核对不一致就删掉刚写的文件并抛 VaultCorrupt。
    """
    _check_key(key)
    plaintext = bytes(plaintext)
    directory = vault_dir(root)
    if not header_path(root).is_file():
        raise VaultMissing(f"还没有保险箱：{header_path(root)}")
    while True:
        file_id = new_file_id()
        path = article_path(root, file_id)
        try:
            _atomic_create(path, encrypt(key, file_id, plaintext))
            break
        except FileExistsError:
            continue
    try:
        ok = decrypt(key, file_id, path.read_bytes()) == plaintext
    except VaultCorrupt:
        ok = False
    except BaseException:
        _unlink_quiet(path)
        raise
    if not ok:
        _unlink_quiet(path)
        _fsync_dir(directory)
        raise VaultCorrupt("写入后读回核对不一致，已删掉刚写的文件")
    return file_id


def read_article(root, key: bytes, file_id: str) -> bytes:
    return decrypt(key, file_id, article_path(root, file_id).read_bytes())


def replace_article(root, key: bytes, file_id: str, plaintext: bytes) -> None:
    """改写已有的一篇（同一个 file_id，新 nonce），原子替换，读回解密逐字节核对。

    原文件不在抛 FileNotFoundError。核对不一致抛 VaultCorrupt：这时磁盘上已经是新文件，
    调用方要按自己留的旧明文再写一次。第 2 步（服务端写回模型结果）加的，不改上面已有的函数。
    """
    _check_key(key)
    plaintext = bytes(plaintext)
    path = article_path(root, file_id)
    if not path.is_file():
        raise FileNotFoundError(f"保险箱里没有这篇：{file_id}")
    _atomic_replace(path, encrypt(key, file_id, plaintext))
    try:
        ok = decrypt(key, file_id, path.read_bytes()) == plaintext
    except VaultCorrupt:
        ok = False
    if not ok:
        raise VaultCorrupt("改写后读回核对不一致")


def list_ids(root) -> list[str]:
    """保险箱里的文章 id（按文件名认 <16 位十六进制>.spark-enc），排好序。没有文件夹返回空列表。"""
    try:
        names = os.listdir(vault_dir(root))
    except OSError:
        return []
    out = []
    for n in names:
        if n.endswith(ARTICLE_SUFFIX) and _FILE_ID_RE.fullmatch(n[:-len(ARTICLE_SUFFIX)]):
            out.append(n[:-len(ARTICLE_SUFFIX)])
    return sorted(out)
