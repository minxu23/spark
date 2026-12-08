"""接口进程入口的防护（云端第 1 步方案 5.3、5.4 节）：Host 检查、来源 IP、令牌、按来源限速、哈希闸门。

- Host：请求头里的 Host 必须等于配置的对外域名（不分大小写，不带端口）。不对就拒绝，不看路径。
- 来源 IP：只有直接连进来的一方是回环地址（Caddy 在本机反代）时，才认 X-Forwarded-For，取最右边一项
  （离我们最近的一跳加的）。写坏了就用直连地址。来源只用于限速和访问日志。
  IPv6 地址按 /64 归成一个来源：一台机器很容易拿到整个 /64 里的地址，逐个算的话限速形同虚设。
- 令牌：只认 Authorization: Bearer <令牌>。网址参数里的 token、access_token 一律拒绝（400），
  免得令牌进浏览器历史、代理日志。
- 按来源限速（SourceLimiter）：同一来源 15 分钟内登录加注册最多 SOURCE_MAX_ATTEMPTS 次，不分成败。
  第 4 批的「来源加邮箱 15 分钟错 5 次」照常在 cloud/accounts/ratelimit 里算，这里是再加的一层，
  挡住「换着邮箱试同一个密码」。只放在进程内存里：接口进程只有一个，重启以后从零算。
  不做「按邮箱锁账号」：那样谁都能故意锁住别人的账号。
- 哈希闸门（AuthGate）：同时在处理的登录、注册、改密码请求最多 MAX_AUTH_IN_FLIGHT 个，多出来的马上回 503。
  scrypt 本身同时最多算 2 个（cloud/accounts/passwords._SLOTS）；闸门再挡住排队等哈希的线程无限增多。

只依赖标准库和 flask 的 request 对象。
"""

from __future__ import annotations

import collections
import ipaddress
import re
import threading
import time
from typing import Optional

SOURCE_WINDOW_SECONDS = 15 * 60
SOURCE_MAX_ATTEMPTS = 30
SOURCE_MAX_TRACKED = 10_000
MAX_AUTH_IN_FLIGHT = 4
MAX_PRIVATE_WRITES_IN_FLIGHT = 4      # 同时在写盘的 PUT /private/file（读完请求体才进这道闸门）
MAX_PRIVATE_BODY_READS_IN_FLIGHT = 8  # 同时在读请求体的 PUT /private/file（每个最多 8 MB 进内存；控内存）
MAX_PRIVATE_BIG_UPLOADS_IN_FLIGHT = 2  # 同时在传的大文件（请求体大于 8 MB，边收边写进 tmp/，不进内存）
TOKEN_QUERY_NAMES = ("token", "access_token")

_BEARER = re.compile(r"^Bearer ([A-Za-z0-9_\-]{1,256})$", re.IGNORECASE)


def host_ok(host_header: Optional[str], domain: str, aliases=()) -> bool:
    """Host 头等于对外域名，或等于旧域名（别名，SPARK_CLOUD_DOMAIN_ALIASES）。只认域名本身，不认带端口、带用户信息的写法。"""
    if not isinstance(host_header, str) or not domain:
        return False
    host = host_header.strip().lower()
    if host.endswith("."):
        host = host[:-1]
    return host == domain.lower() or host in {a.lower() for a in aliases}


def _parse_ip(text: str):
    try:
        return ipaddress.ip_address((text or "").strip())
    except ValueError:
        return None


def _is_loopback(ip) -> bool:
    if ip is None:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or (mapped is not None and mapped.is_loopback)


def client_ip(remote_addr: Optional[str], forwarded_for: Optional[str]) -> str:
    """请求的真实来源（规整过的 IP 文字）。只在直连方是回环地址时认 X-Forwarded-For 的最右一项。"""
    direct = _parse_ip(remote_addr or "")
    chosen = direct
    if _is_loopback(direct) and forwarded_for:
        last = forwarded_for.split(",")[-1]
        forwarded = _parse_ip(last)
        if forwarded is not None:
            chosen = forwarded
    if chosen is None:
        return "unknown"
    mapped = getattr(chosen, "ipv4_mapped", None)
    return str(mapped if mapped is not None else chosen)


def rate_source(ip_text: str) -> str:
    """限速用的来源键：IPv4 原样，IPv6 取所在的 /64。"""
    ip = _parse_ip(ip_text)
    if ip is not None and ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return ip_text


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    """从 Authorization 头里取令牌。写法不对返回 None。"""
    if not isinstance(authorization, str):
        return None
    m = _BEARER.match(authorization.strip())
    return m.group(1) if m else None


def token_in_query(args) -> bool:
    return any(name in args for name in TOKEN_QUERY_NAMES)


class SourceLimiter:
    """同一来源在窗口里最多 max_attempts 次。hit() 先查再记，在锁里做，并发请求不会一起溜过去。"""

    def __init__(self, max_attempts: int = SOURCE_MAX_ATTEMPTS, window: int = SOURCE_WINDOW_SECONDS,
                 max_tracked: int = SOURCE_MAX_TRACKED, clock=time.monotonic):
        self.max_attempts = max_attempts
        self.window = window
        self.max_tracked = max_tracked
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: "collections.OrderedDict[str, collections.deque]" = collections.OrderedDict()

    def _prune(self, now: float) -> None:
        start = now - self.window
        for key in list(self._hits):
            q = self._hits[key]
            while q and q[0] <= start:
                q.popleft()
            if not q:
                del self._hits[key]

    def hit(self, source: str) -> Optional[int]:
        """记一次。窗口里已经满了返回要等的秒数（这次不记），没满返回 None。"""
        now = self._clock()
        with self._lock:
            q = self._hits.get(source)
            if q is not None:
                while q and q[0] <= now - self.window:
                    q.popleft()
                if len(q) >= self.max_attempts:
                    return max(1, int(q[0] + self.window - now) + 1)
            if q is None:
                if len(self._hits) >= self.max_tracked:
                    self._prune(now)
                while len(self._hits) >= self.max_tracked:
                    self._hits.popitem(last=False)          # 记的来源太多：丢掉最久没来的
                q = self._hits[source] = collections.deque()
            q.append(now)
            self._hits.move_to_end(source)
            return None


class AuthGate:
    """同时在处理的要算密码哈希的请求数上限。拿不到马上失败，不排队。"""

    def __init__(self, limit: int = MAX_AUTH_IN_FLIGHT):
        self.limit = limit
        self._sem = threading.BoundedSemaphore(limit)

    def try_enter(self) -> bool:
        return self._sem.acquire(blocking=False)

    def leave(self) -> None:
        self._sem.release()
