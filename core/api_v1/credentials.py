"""设备入口的令牌和自签证书（决定 8）。

都放在 SPARK_HOME/device-entry/ 下（core/paths.spark_home()）：
- token：设备令牌，权限 0600；
- cert.pem：自签证书；
- key.pem：证书私钥，权限 0600。
目录本身权限 0700。

令牌不写进日志、不写进 settings.json、不出现在任何接口返回里。
比对用 hmac.compare_digest。
证书用系统的 openssl 命令行生成，不引入第三方依赖。
手机在数据线同步时拿到令牌和证书指纹（E1 做），以后只认这个指纹。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import ssl
import subprocess
import tempfile
import threading

from core import paths

DIRNAME = "device-entry"
TOKEN_FILE = "token"
CERT_FILE = "cert.pem"
KEY_FILE = "key.pem"
TOKEN_BYTES = 32            # secrets.token_urlsafe(32)：43 个字符，256 位
CERT_DAYS = 3650            # 手机按指纹认证书，不看有效期；换证书就要重新数据线同步
CERT_SUBJECT = "/CN=Spark device entry"

_lock = threading.Lock()


def entry_dir() -> str:
    return os.path.join(paths.spark_home(), DIRNAME)


def token_path() -> str:
    return os.path.join(entry_dir(), TOKEN_FILE)


def cert_path() -> str:
    return os.path.join(entry_dir(), CERT_FILE)


def key_path() -> str:
    return os.path.join(entry_dir(), KEY_FILE)


def _ensure_dir() -> str:
    d = entry_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _write_private(path: str, data: bytes) -> bool:
    """写一个 0600 的文件，已经有了就不覆盖。写成返回 True；别人先写了返回 False。"""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")   # mkstemp 建的文件就是 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        try:
            os.link(tmp, path)   # 目标已存在时失败，不会覆盖别的进程刚写好的
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(tmp)


def _read_private(path: str) -> bytes:
    if os.stat(path).st_mode & 0o077:
        os.chmod(path, 0o600)
    with open(path, "rb") as f:
        return f.read()


# ---------------------------------------------------------------- 令牌

def device_token() -> str:
    """取设备令牌，没有就生成一个。返回值只给鉴权和数据线同步用，不许打日志。"""
    import secrets
    with _lock:
        path = token_path()
        if not os.path.exists(path):
            _ensure_dir()
            _write_private(path, (secrets.token_urlsafe(TOKEN_BYTES) + "\n").encode("ascii"))
        token = _read_private(path).decode("ascii").strip()
    if not token:
        raise RuntimeError("设备令牌文件是空的")
    return token


def existing_token() -> str | None:
    """只读：令牌文件在、内容不空就返回令牌，否则返回 None。不生成令牌。
    给数据线同步把令牌带给手机用（core/cable_sync.server_link），返回值不许打日志。"""
    path = token_path()
    if not os.path.isfile(path):
        return None
    try:
        token = _read_private(path).decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


def rotate_token() -> str:
    """换一个新令牌，旧令牌立即失效。本批没有界面，只留函数。"""
    import secrets
    with _lock:
        _ensure_dir()
        new = secrets.token_urlsafe(TOKEN_BYTES)
        d = entry_dir()
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write((new + "\n").encode("ascii"))
            os.chmod(tmp, 0o600)
            os.replace(tmp, token_path())
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return new


def token_matches(provided: str | None) -> bool:
    """比对客户端给的令牌。没有令牌文件时一律不通过（不在这里顺手生成）。"""
    if not provided:
        return False
    path = token_path()
    if not os.path.exists(path):
        return False
    try:
        expected = _read_private(path).decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        return False
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("ascii"))


# ---------------------------------------------------------------- 证书

class CertError(RuntimeError):
    pass


def _openssl() -> str:
    exe = shutil.which("openssl")
    if not exe:
        raise CertError("找不到 openssl 命令，没法生成设备入口的证书")
    return exe


def ensure_certificate() -> tuple[str, str]:
    """返回 (证书路径, 私钥路径)，没有就生成一份自签证书。"""
    with _lock:
        cert, key = cert_path(), key_path()
        if os.path.exists(cert) and os.path.exists(key):
            if os.stat(key).st_mode & 0o077:
                os.chmod(key, 0o600)
            return cert, key
        d = _ensure_dir()
        work = tempfile.mkdtemp(dir=d, prefix=".gen-")   # 0700
        try:
            wkey, wcert = os.path.join(work, KEY_FILE), os.path.join(work, CERT_FILE)
            # 2048 位 RSA：系统自带的 LibreSSL 和 Homebrew 的 OpenSSL 都认这套参数
            r = subprocess.run(
                [_openssl(), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
                 "-days", str(CERT_DAYS), "-subj", CERT_SUBJECT, "-keyout", wkey, "-out", wcert],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=60, check=False)
            if r.returncode != 0 or not os.path.exists(wkey) or not os.path.exists(wcert):
                raise CertError("openssl 生成证书失败：" + r.stderr.decode("utf-8", "replace").strip()[-300:])
            os.chmod(wkey, 0o600)
            os.chmod(wcert, 0o644)
            # 先放私钥再放证书：别处只在两个都在时才认为证书齐了
            os.replace(wkey, key)
            os.replace(wcert, cert)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return cert, key


def certificate_ready() -> bool:
    """只读：证书和私钥都已经生成了才返回 True。不生成证书。"""
    return os.path.isfile(cert_path()) and os.path.isfile(key_path())


def fingerprint(cert_file: str | None = None) -> str:
    """证书的 SHA-256 指纹：DER 编码的哈希，64 位小写十六进制，不带冒号。"""
    with open(cert_file or cert_path(), "r", encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return hashlib.sha256(der).hexdigest()


def server_ssl_context() -> ssl.SSLContext:
    """设备入口用的 TLS 上下文：至少 TLS 1.2，证书没有就先生成。"""
    cert, key = ensure_certificate()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
