"""管理后台入口的规则（云端第 2 步方案 4.3 节「防越权」第 3、6 条）。只用标准库。

- Host：只认回环的写法 127.0.0.1、localhost、[::1]，可以带端口（隧道的本地端口可以换，
  见 cloud/deploy/scripts/gcp/console-tunnel.sh 的 --local-port）。别的一律拒绝：挡 DNS 重绑定
  （重绑定时 Host 是对方的域名）。
- Origin：除 GET、HEAD 以外的请求必须带 Origin，且等于「本次请求的协议://Host」。不带也拒绝
  （浏览器提交表单都带 Origin；不认「没带就放行」）。带了 Sec-Fetch-Site 的，必须是 same-origin。
- CSRF：登录以后的表单令牌 = HMAC-SHA256(会话令牌原文, 固定标签)。跟会话绑定，库里不存；
  别的会话的令牌对不上。登录页用另一个随机值，放在只给 /login 的 Cookie 里，表单里带同一个值（双重提交）。
- Cookie：HttpOnly、SameSite=Strict、Path 写明。Secure 只在走 HTTPS 时加：经隧道走的是
  http://127.0.0.1，Safari 收不收带 Secure 的 Cookie 未验证（方案 4.3 节）。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Optional

SESSION_COOKIE = "spark_console"
LOGIN_COOKIE = "spark_console_login"
LOGIN_COOKIE_PATH = "/login"
LOGIN_COOKIE_MAX_AGE = 3600
CSRF_FIELD = "csrf"
MAX_TOKEN_LENGTH = 256
SAFE_METHODS = frozenset({"GET", "HEAD"})

_HOST = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?$", re.IGNORECASE)
_TOKEN = re.compile(r"^[A-Za-z0-9_\-]{1,256}$")
_CSRF_LABEL = b"spark-console-csrf-v1"


def host_ok(host_header: Optional[str]) -> bool:
    """Host 是回环的写法（可以带端口）。末尾带点、带用户信息、别的 IP、域名都不认。"""
    if not isinstance(host_header, str):
        return False
    m = _HOST.fullmatch(host_header)        # fullmatch：「$」会放过末尾的换行
    if m is None:
        return False
    port = m.group(2)
    return port is None or 1 <= int(port[1:]) <= 65535


def origin_ok(origin: Optional[str], host_header: Optional[str], secure: bool) -> bool:
    """Origin 等于本次请求的「协议://Host」。不带、写 null、端口或主机不同：都不对。"""
    if not isinstance(origin, str) or not host_ok(host_header):
        return False
    scheme = "https" if secure else "http"
    return hmac.compare_digest(origin.strip().lower().encode("utf-8", "replace"),
                               f"{scheme}://{host_header.strip().lower()}".encode("utf-8"))


def public_origin_ok(origin: Optional[str], host_header: Optional[str]) -> bool:
    """公网模式（Host 已经按站点域名核过）：Origin 要正好是 https://<Host>。"""
    if not isinstance(origin, str) or not isinstance(host_header, str) or not host_header.strip():
        return False
    return hmac.compare_digest(origin.strip().lower().encode("utf-8", "replace"),
                               f"https://{host_header.strip().lower()}".encode("utf-8", "replace"))


def fetch_site_ok(value: Optional[str]) -> bool:
    """Sec-Fetch-Site：没带的放行（老浏览器、测试客户端，Origin 已经核过），带了必须是 same-origin。"""
    return value is None or value.strip().lower() == "same-origin"


def token_shape_ok(token: Optional[str]) -> bool:
    return isinstance(token, str) and bool(_TOKEN.fullmatch(token))


def csrf_for(session_token: str) -> str:
    """跟会话绑定的表单令牌。会话令牌原文只在 HttpOnly 的 Cookie 里，页面上只出现这个派生值。"""
    return hmac.new(session_token.encode("utf-8"), _CSRF_LABEL, hashlib.sha256).hexdigest()


def same_secret(given: Optional[str], expected: str) -> bool:
    if not isinstance(given, str) or not given or len(given) > MAX_TOKEN_LENGTH:
        return False
    return hmac.compare_digest(given.encode("utf-8", "replace"), expected.encode("utf-8"))


def new_login_nonce() -> str:
    return secrets.token_urlsafe(32)


def cookie_options(secure: bool, *, path: str = "/") -> dict:
    """set_cookie 的参数。Secure 只在 HTTPS 上加（见本模块开头）。"""
    return {"httponly": True, "samesite": "Strict", "path": path, "secure": bool(secure)}
