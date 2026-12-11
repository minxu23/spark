"""订阅链接的规整和个人令牌检查（v0.6 批 6a，docs/云端规格/v0.6-内容流转.md 3.4 节）。纯函数，不联网。

- normalize_link：同一个源的不同写法变成同一个字符串（小写主机名、去默认端口、去片段、去末尾斜杠、查询参数排序）。
  订阅建议判重用它；6c 比较私人订阅和公共订阅也用它，不另写一份。
- token_problem：链接里带个人令牌、账号密码时，返回给人看的原因；没问题返回 None。
  路径里的令牌（/feed/<令牌>/rss）查不出来，不在这里拦，由管理员在批准页确认。
- link_identity：规整后链接的 sha256（十六进制）。
"""

from __future__ import annotations

import hashlib
import urllib.parse
from typing import Optional

# 查询参数名（小写）里含这些字，当作个人令牌。子串匹配：宁可多拦，不要漏
TOKEN_PARAM_PARTS = ("token", "key", "auth", "secret", "sig", "passwd", "password", "pwd")
TOKEN_MESSAGE = "这个链接带有个人令牌，不能作为公共订阅"
CREDENTIAL_MESSAGE = "链接里带有账号密码，不能作为公共订阅"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_link(url: str) -> str:
    """规整链接。不是 http、https 的公网写法抛 ValueError。"""
    parts = urllib.parse.urlsplit((url or "").strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        raise ValueError("链接要以 http:// 或 https:// 开头")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("链接写法不对") from None
    shown_host = f"[{host}]" if ":" in host else host
    netloc = shown_host if port in (None, _DEFAULT_PORTS[scheme]) else f"{shown_host}:{port}"
    path = parts.path.rstrip("/")
    pairs = sorted(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query = urllib.parse.urlencode(pairs)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def token_problem(url: str) -> Optional[str]:
    """带账号密码或个人令牌的链接：返回原因。链接写法不对也当作有问题（由调用方先校验写法）。"""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return "链接写法不对"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return CREDENTIAL_MESSAGE
    for name, _value in pairs:
        lowered = name.lower()
        if any(part in lowered for part in TOKEN_PARAM_PARTS):
            return TOKEN_MESSAGE
    return None


def link_identity(url: str) -> str:
    return hashlib.sha256(normalize_link(url).encode("utf-8")).hexdigest()
