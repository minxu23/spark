"""管理请求里的链接在联网之前先过这一关（云端第 2 步方案 7.2 节第 5 批、8.1 第 6 条）。

管理员在后台填的链接由 worker 去抓。worker 在云主机上，169.254.169.254 是元数据服务，能换到服务账号的令牌；
内网里还有别的主机。部署那边给 worker 单元加了 IPAddressDeny，这里在代码层面再挡一道：

- 只收 http、https；不带账号密码；没有空白。写法检查沿用 cloud/public/subscriptions.check_url。
- 主机名是 localhost、*.local、*.internal 这类本机或内网名字：拒（名单同 cloud/processing/policy）。
- 主机名先解析。解析结果里只要有一个地址不是公网地址，整条拒：回环、内网（10/8、172.16/12、192.168/16、
  fc00::/7）、链路本地（169.254/16、fe80::/10，含元数据地址）、运营商 NAT（100.64/10）、未指定、组播、
  保留段。IPv6 里夹带的 IPv4（::ffff:a.b.c.d、6to4、Teredo、NAT64）按里面那个 IPv4 再判一次。
- 解析不了、解析结果为空：拒（核对不了就不连）。
- IP 写法（含 127.1、0x7f.1 这类简写）也走解析：系统解析器把它们换成真正的地址，再按上面的规则判。

- 主机名只收 ASCII（中文域名要写成 xn-- 的形式）：这里用的 idna 编码和 yt-dlp 的可能不一样，
  同一个名字两边会换成不同的域名。

做不到的（写在这里，免得以为挡住了）：
- 这里解析完，真正抓取时 core/sources、yt-dlp 会再解析一次，中间 DNS 换了答案（rebinding）这里管不着。
- 跳转后的地址、订阅源里的文章链接不经过这里。core/sources 连接时只连自己检查过的地址，
  只拦回环、链路本地（含元数据地址）、未指定、组播；跳到 10/8、172.16/12、192.168/16、100.64/10 只记警告，照样连。
  yt-dlp 那条路没有这层检查。
- 这些情况的最后一道是 worker 单元的 IPAddressDeny。

resolve(host, port) 返回地址文字的列表。测试把它换成替身，不真的解析。
"""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse

from cloud.processing.policy import _LOCAL_NAMES, _LOCAL_SUFFIXES
from cloud.public import subscriptions as public_subs

# 64:ff9b::/96 是公用的 NAT64 前缀，64:ff9b:1::/48 是本地自用的那段（RFC 8215）
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


class BlockedURL(ValueError):
    """链接不合规，或指向本机、内网、元数据地址。消息直接给人看，不含解析出的地址以外的东西。"""


def resolve(host: str, port: int) -> list[str]:
    """系统解析器：返回这个主机名的全部地址（文字）。"""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _embedded_ipv4(ip) -> list:
    if ip.version != 6:
        return []
    out = [a for a in (ip.ipv4_mapped, ip.sixtofour, ip.teredo and ip.teredo[1]) if a]
    if any(ip in net for net in _NAT64):
        out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    n = int(ip)
    if n >> 32 == 0 and n > 1:   # 老式的 ::a.b.c.d
        out.append(ipaddress.IPv4Address(n))
    return out


def address_allowed(text: str) -> bool:
    """一个地址能不能连：它和它夹带的 IPv4 都得是公网地址，且不是组播。"""
    try:
        ip = ipaddress.ip_address(str(text).split("%", 1)[0])
    except ValueError:
        return False
    for addr in (ip, *_embedded_ipv4(ip)):
        if not addr.is_global or addr.is_multicast or addr.is_loopback or addr.is_link_local \
                or addr.is_private or addr.is_reserved or addr.is_unspecified:
            return False
    return True


def check(url: str, *, resolver=None) -> str:
    """核对一条要让 worker 去连的链接。合规返回规整后的链接；不合规抛 BlockedURL。
    resolver 不给时用模块里的 resolve（测试换掉它）。"""
    try:
        text = public_subs.check_url(url)
    except public_subs.SubscriptionError as e:
        raise BlockedURL(str(e)) from None
    parts = urllib.parse.urlsplit(text)
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise BlockedURL("链接的端口不对") from None
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BlockedURL("链接里没有主机名")
    if not host.isascii():
        raise BlockedURL("主机名只收 ASCII，中文域名请写成 xn-- 的形式")
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        raise BlockedURL(f"链接指向本机或内网的名字：{host}")
    try:
        addrs = list((resolver or resolve)(host, port))
    except (OSError, UnicodeError, ValueError):
        raise BlockedURL(f"解析不了主机名：{host}") from None
    if not addrs:
        raise BlockedURL(f"解析不了主机名：{host}")
    for a in addrs:
        if not address_allowed(a):
            raise BlockedURL(f"链接指向本机、内网或元数据地址，不连：{host}")
    return text


def _private_connection(url: str):
    """Verify and pin DNS results for private-feed traffic and every redirect."""
    from core import sources

    addrs = []

    def checked_resolver(host, port):
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addrs.extend((info[0], info[4]) for info in infos)
        return [info[4][0] for info in infos]

    if not url.isascii() or not url.isprintable():
        raise BlockedURL("订阅链接必须使用有效的网址格式")
    parts = urllib.parse.urlsplit(check(url, resolver=checked_resolver))
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.fragment:
        raise BlockedURL("私人订阅只连接 HTTPS")
    connection = sources._PinnedHTTPSConnection(parts.hostname, parts.port or 443, pinned=addrs, timeout=12)
    target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    return connection, target


def fetch_private(url: str, limit: int) -> tuple[bytes, str]:
    """Direct HTTPS without environment proxies, cookies, or user-supplied request headers."""
    import time
    from core import sources

    deadline = time.monotonic() + 40
    for _ in range(5):
        if time.monotonic() >= deadline:
            raise TimeoutError()
        connection, target = _private_connection(url)
        try:
            connection.request("GET", target, headers={"User-Agent": "Spark/1.0"})
            with connection.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location:
                        raise RuntimeError("跳转地址缺失")
                    url = urllib.parse.urljoin(url, location)
                    continue
                if response.status != 200:
                    raise RuntimeError(f"订阅来源返回 HTTP {response.status}")
                result = bytearray()
                while len(result) <= limit:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    chunk = response.read1(min(64 * 1024, limit + 1 - len(result)))
                    if not chunk:
                        return (sources._gunzip_capped(bytes(result), limit)
                                if result[:2] == b"\x1f\x8b" else bytes(result)), url
                    result.extend(chunk)
                raise RuntimeError("订阅或音频超过大小上限")
        finally:
            connection.close()
    raise RuntimeError("订阅跳转次数过多")
