"""
非本地/非 YouTube 来源的发现 + 抓取：RSS/Atom 订阅、Apple Podcast（转发到它
背后真正的 RSS）、微信公众号单篇文章、任意网页文章，外加从一段自由文本里
批量提取链接的小工具（extract_urls）。

放进 core/ 而不是某个具体 app 目录下，是因为会议整理（把这类来源整理成
带小结的文字记录）和洞察分析（把这类来源导入成笔记库外的临时笔记）都
需要同一套抓取/解析逻辑——两边只是"抓到内容之后怎么用"不同，"怎么把内容
抓下来"应该只有一份实现。

对 summit/pipeline.py 暴露的两种统一形状：
  - fetch_xxx_playlist(url) -> {summit_title, playlist_id, entries, content_type}
  - fetch_source_text(entry, cache_dir) -> {paragraphs, speakers, speaker_mode, lang} | None
  - fetch_source_article(entry, cache_dir) -> {markdown, images, lang, paragraphs, …} | None（信息文章写成剪藏写法用）
洞察分析走的是更底层的 fetch_generic_article_entry / fetch_wechat_article_playlist /
fetch_rss_playlist 等函数，自己把结果拼成笔记，不需要上面这两种形状。
"""

from __future__ import annotations

import calendar
import contextlib
import contextvars
import functools
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import xml.etree.ElementTree as ET
from datetime import date, datetime
from statistics import median
from typing import Callable, Optional

import feedparser
from bs4 import BeautifulSoup, Comment

from core import atomic
from core import doctime

# User-Agent 只在 core/user_agent.py 定：默认 Spark/1.0，只有 mp.weixin.qq.com 用浏览器 UA（2026-12-03 定）
from core.user_agent import SPARK_UA, user_agent_for  # noqa: F401  （SPARK_UA 转出给调用方用）


# --------------------------------------------------------------------------
# 从一段自由文本（聊天记录、笔记之类）里批量抠出链接——两边都要用：会议整理
# 拿去逐条解析成独立议题，洞察分析拿去逐条导入成笔记。
# --------------------------------------------------------------------------

_URL_IN_TEXT_RE = re.compile(
    # URL 本身只会是 ASCII，中文文本紧贴在链接后面时没有空格分隔（"看这篇：https://x，还有…"），
    # 必须显式排除中文标点/汉字，不然会把后面一整句话也吞进链接里。
    r'https?://[^\s<>"\')\]　-〿＀-￯一-鿿㐀-䶿]+',
    re.IGNORECASE,
)
_URL_TRAILING_PUNCT_RE = re.compile(r'[.,;:!?、，。！？）】》"\'\)\]]+$')


def extract_urls(text: str) -> list[str]:
    """从一段自由文本里抠出全部链接，去重但保留首次出现的顺序。常见的中文/
    英文标点经常会紧贴在链接后面（"看这篇：https://xxx。"），这类尾部标点要
    剥掉，不然链接本身就是错的，请求肯定失败。
    """
    seen: set[str] = set()
    urls: list[str] = []
    for m in _URL_IN_TEXT_RE.finditer(text or ""):
        u = _URL_TRAILING_PUNCT_RE.sub("", m.group(0))
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


# 抠出来的正文太短（付费墙提示、"仅限登录查看"之类的空壳）就不当作有效内容，
# 避免把这种空壳存进缓存当成"抓到了"。RSS/公众号正文长度差异很大，门槛给得松一点
# （Substack 那边同类阈值是 300，这里保持独立，互不影响）。
_MIN_PLAIN_BODY_LEN = 120


def _stable_id(s: str) -> str:
    """RSS guid / 文章链接不一定适合直接当文件名（可能带斜杠、特殊字符、过长），
    统一换成一个短而稳定的 id——同一个 guid/链接每次都会得到相同的 id，重跑/补生成
    不会认成新条目。"""
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]


# 单次下载的上限：文章/PDF/sitemap 都远小于这个数，超过的多半是链接指错了地方
# （视频、安装包），没必要整个读进内存。
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024


# --------------------------------------------------------------------------
# 内网地址提醒：10/8、192.168/16、100.64/10、fc00::/7 这类不是公网的地址照常抓
# （NAS、公司内网的 RSS 都是正经用法），但要让用户知道——链接可能是 feed 里
# 别人写的。提醒走"收集器"：任务开头用 collect_fetch_warnings() 圈出一段范围，
# 范围内同一个主机只提醒一次，由调用方决定写进任务日志还是随接口结果返回。
# 用 contextvars 而不是全局变量：几个任务在不同线程里同时跑，互不串台。
# --------------------------------------------------------------------------

class FetchWarnings:
    def __init__(self, sink: Optional[Callable[[str], None]] = None):
        self.messages: list[str] = []
        self._hosts: set[str] = set()
        self._sink = sink
        self._lock = threading.Lock()

    def add(self, host: str, message: str) -> None:
        with self._lock:
            if host in self._hosts:
                return
            self._hosts.add(host)
            self.messages.append(message)
        if self._sink:
            self._sink(message)


_warnings: contextvars.ContextVar[Optional[FetchWarnings]] = contextvars.ContextVar("fetch_warnings", default=None)


@contextlib.contextmanager
def collect_fetch_warnings(sink: Optional[Callable[[str], None]] = None):
    """圈出一个任务范围：范围内的抓取遇到内网地址时，每个主机提醒一次。
    sink 给了就每条立刻交给它（写任务日志用）；不管给没给，messages 里都有全部提醒。
    注意 contextvars 不会自动带进线程池的工作线程，并发抓取的调用方要在
    每个工作线程里各自开一个。"""
    collector = FetchWarnings(sink)
    token = _warnings.set(collector)
    try:
        yield collector
    finally:
        _warnings.reset(token)


def _private_address_warning(host: str, ip) -> None:
    message = f"{host} 指向内网地址（{ip}），已照常抓取；如果不是你自己的服务，留意这条来源"
    collector = _warnings.get()
    if collector is not None:
        collector.add(host, message)
    else:
        # 没有任务在收集（直接调用、测试之类）：至少在服务日志里留一笔
        print(f"⚠️ {message}", file=sys.stderr)


def _check_fetchable(url: str, refuse_private: bool = False) -> list:
    """要抓的链接很多不是用户亲手填的（feed 里的文章链接、robots.txt 里声明的
    sitemap），只放行公网上的 http/https：file:// 会把本机文件读进笔记、发给模型；
    本机回环和链路本地地址（云主机元数据之类）也不该被一条 feed 条目支使去访问。
    内网地址不拦，只提醒（见 collect_fetch_warnings）。

    返回检查过的地址 [(family, sockaddr)]：真正连接时只连这几个，不再重新解析——
    否则检查完之后 DNS 换了答案（rebinding），连上的就是没检查过的地址。"""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise urllib.error.URLError(f"只支持 http/https 链接：{url}")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise urllib.error.URLError(f"链接里没有主机名：{url}")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, ValueError) as e:
        raise urllib.error.URLError(f"解析不了主机名 {host}：{e}") from e
    private = None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        embedded = _embedded_ipv4(ip)
        for addr in (ip, *embedded):
            if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
                raise urllib.error.URLError(f"不抓取本机/链路本地地址：{host}")
        # 夹带 IPv4 的 IPv6（6to4、NAT64）按里面那个 IPv4 算：2002:808:808:: 本身
        # 不算"全局"地址，可它连的是 8.8.8.8
        if private is None and not all(a.is_global for a in (embedded or [ip])):
            private = ip
    if private is not None:
        if refuse_private:   # 下载文件这一路：内网地址直接拒绝，不只提醒
            raise urllib.error.URLError(f"不访问内网地址：{host}")
        _private_address_warning(host, private)
    return [(info[0], info[4]) for info in infos]


# 64:ff9b::/96 是公用的 NAT64 前缀，64:ff9b:1::/48 是本地自用的那段（RFC 8215）
_NAT64_PREFIXES = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def _embedded_ipv4(ip) -> list:
    """IPv6 地址里夹带的 IPv4 地址：::ffff:a.b.c.d、老式的 ::a.b.c.d、NAT64、
    6to4、Teredo。ipaddress 不会把 64:ff9b::7f00:1 当成回环，可在 NAT64 网络上
    它连的就是 127.0.0.1。"""
    if ip.version != 6:
        return []
    out = [a for a in (ip.ipv4_mapped, ip.sixtofour, ip.teredo and ip.teredo[1]) if a]
    n = int(ip)
    if ip in _NAT64_PREFIXES[0] or (n >> 32 == 0 and n > 1):
        out.append(ipaddress.IPv4Address(n & 0xFFFFFFFF))
    if ip in _NAT64_PREFIXES[1]:
        v4 = ipaddress.IPv4Address(n & 0xFFFFFFFF)  # /96 排布
        if not v4.is_unspecified:
            out.append(v4)
        # 本地自用段里运营方可以选 /48、/56、/64 的前缀，IPv4 按 RFC 6052 拆开
        # 放、跳过第 64-71 位。哪种都可能，逐一试；不合规范（u 字节或尾部非零）
        # 或者解出 0.0.0.0 的不算——那是排布没对上，不是真的指向 0.0.0.0。
        for plen in (48, 56, 64):
            v4 = _rfc6052_ipv4(n, plen)
            if v4 is not None and not v4.is_unspecified:
                out.append(v4)
    return out


def _rfc6052_ipv4(n: int, plen: int):
    bits = format(n, "0128b")
    if "1" in bits[64:72]:
        return None
    rest = bits[plen:64] + bits[72:]
    if "1" in rest[32:]:
        return None
    return ipaddress.IPv4Address(int(rest[:32], 2))


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跳转后的地址也要过一遍 _check_fetchable，不然公网页面一个 302 就能绕过去；
    检查出的地址同样钉在新请求上。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        addrs = _check_fetchable(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            _pin(new, newurl, addrs)
            # UA 按跳转后的主机重新定（跳进、跳出 mp.weixin.qq.com 都换）；调用方显式给的 UA（小红书手机 UA）照旧带着
            if getattr(req, "_spark_auto_ua", False):
                new.add_header("User-Agent", user_agent_for(newurl))
                new._spark_auto_ua = True
        return new


def _pin(req: urllib.request.Request, url: str, addrs) -> None:
    req._spark_pinned = ((urllib.parse.urlparse(url).hostname or "").rstrip(".").lower(), addrs)


def _pinned_addrs(req: urllib.request.Request):
    """这次请求该连的地址；走代理时返回 None（连的是代理，目标域名由代理去解析）。
    请求上没钉地址、或者钉的不是这个主机，就当场检查一遍——宁可多解析一次，
    也不连没检查过的地址。"""
    if req._tunnel_host or req.has_proxy():
        return None
    host = (urllib.parse.urlparse(req.full_url).hostname or "").rstrip(".").lower()
    pinned = getattr(req, "_spark_pinned", None)
    if pinned and pinned[0] == host and pinned[1]:
        return pinned[1]
    return _check_fetchable(req.full_url)


def _connect_pinned(addrs, address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """socket.create_connection 的替身：不管传进来的主机名，只连检查过的地址
    （端口仍以连接对象上的为准），逐个试，都连不上就抛最后一个错。"""
    port = address[1]
    last = None
    for family, sockaddr in addrs:
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect((sockaddr[0], port, *sockaddr[2:]))
            return sock
        except OSError as e:
            last = e
            if sock is not None:
                sock.close()
    raise last or OSError(f"没有可连接的地址：{address[0]}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, pinned=None, **kwargs):
        super().__init__(*args, **kwargs)
        if pinned is not None:
            self._create_connection = functools.partial(_connect_pinned, pinned)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TCP 连到钉住的 IP；self.host 还是原来的主机名，所以 SNI、证书校验、
    Host 头都照旧按域名来。"""

    def __init__(self, *args, pinned=None, **kwargs):
        super().__init__(*args, **kwargs)
        if pinned is not None:
            self._create_connection = functools.partial(_connect_pinned, pinned)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(functools.partial(_PinnedHTTPConnection, pinned=_pinned_addrs(req)), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(functools.partial(_PinnedHTTPSConnection, pinned=_pinned_addrs(req)), req,
                            context=self._context)


# 代理：build_opener 默认带 ProxyHandler，照旧认 HTTP(S)_PROXY / NO_PROXY 环境变量
# 和 macOS 系统代理设置。走代理时 TCP 连的是代理，目标域名由代理自己解析，这边
# 钉不住 IP——本地那次检查只能算尽力而为，内网提醒也按本地解析的结果给。
_opener = urllib.request.build_opener(_SafeRedirectHandler, _PinnedHTTPHandler, _PinnedHTTPSHandler)

# 最近一次 _http_get 经 HTTP 跳转后最终落到的链接：文章页里 meta refresh 的相对链接要按它补全。
# 不改 _http_get 的返回值，免得动到所有调用方；测试里换掉 _http_get 时这里是 None，按请求的链接算。
_last_final_url: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("last_final_url", default=None)


def _http_get(url: str, timeout: int = 20, max_bytes: int = MAX_DOWNLOAD_BYTES, user_agent: str = "") -> bytes:
    """GET 一个公网 http/https 链接。网络层面的各种失败（超时、连接被重置、读到一半
    断开、链接格式不对）统一包成 urllib.error.URLError——调用方只需要接这一种
    （HTTPError 是它的子类，照旧能按状态码区分）。"""
    addrs = _check_fetchable(url)
    # user_agent：调用方显式指定（小红书要手机浏览器 UA）；不给就按网址定（core/user_agent.py），跳转后按新主机重定
    req = urllib.request.Request(url, headers={"User-Agent": user_agent or user_agent_for(url)})
    req._spark_auto_ua = not user_agent
    _pin(req, url, addrs)
    try:
        with _opener.open(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
            _last_final_url.set(resp.geturl())
    except urllib.error.URLError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise urllib.error.URLError(f"{type(e).__name__}: {e}") from e
    if len(data) > max_bytes:
        raise urllib.error.URLError(f"内容超过 {max_bytes // (1024 * 1024)} MB，不下载")
    if data[:2] == b"\x1f\x8b":
        # 有些站不管请求头，照样回 gzip 压缩过的正文（urllib 不会自动解压）。
        # 解压后的大小也要卡上限：50MB 的全零压缩包能展开成几十 GB。
        data = _gunzip_capped(data, max_bytes)
    return data


def http_probe_size(url: str, timeout: int = 15, public_only: bool = False) -> Optional[int]:
    """文件总大小（字节）：发 Range: bytes=0-0，看 Content-Range 的总长。HEAD 在 video.twimg.com 上不给长度。
    取不到（链接过期、服务端不认 Range、网络出错）返回 None；不读正文。"""
    try:
        addrs = _check_fetchable(url, refuse_private=public_only)
        req = urllib.request.Request(url, headers={"User-Agent": user_agent_for(url), "Range": "bytes=0-0"})
        req._spark_auto_ua = True
        _pin(req, url, addrs)
        with _opener.open(req, timeout=timeout) as resp:
            m = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range", ""))
            if m:
                return int(m.group(1))
            length = resp.headers.get("Content-Length", "")
            return int(length) if resp.status == 200 and length.isdigit() else None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return None


def http_download(url: str, dest: str, max_bytes: int, timeout: int = 60, total_timeout: int = 1800) -> int:
    """把一个公网链接流式写进 dest（调用方给 .partial 路径）。超过 max_bytes 就停并抛 URLError，已写的内容由调用方删。
    timeout 只管单次读；total_timeout 管整个下载（慢速服务一点一点给也要停）。
    内网地址拒绝；dest 必须是新文件：已有同名的（包括符号链接）不跟随、不覆盖，抛 URLError。
    返回写了多少字节。网络层失败都包成 URLError，同 _http_get。"""
    addrs = _check_fetchable(url, refuse_private=True)
    req = urllib.request.Request(url, headers={"User-Agent": user_agent_for(url)})
    req._spark_auto_ua = True
    _pin(req, url, addrs)
    total = 0
    deadline = time.monotonic() + total_timeout
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with _opener.open(req, timeout=timeout) as resp, os.fdopen(os.open(dest, flags, 0o644), "wb") as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                if time.monotonic() > deadline:
                    raise urllib.error.URLError(f"下载超过 {total_timeout // 60} 分钟，停了")
                total += len(chunk)
                if total > max_bytes:
                    raise urllib.error.URLError(f"超过 {max_bytes // (1024 * 1024)} MB，不下载")
                out.write(chunk)
    except urllib.error.URLError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise urllib.error.URLError(f"{type(e).__name__}: {e}") from e
    return total


def _gunzip_capped(data: bytes, max_bytes: int) -> bytes:
    """解压 gzip，解压后的总大小也卡在 max_bytes 以内。gzip 可以是几段首尾相接
    （每段一个完整的 gzip 成员），要一段段解完；最后一段没结束说明传到一半断了，
    那就不是完整的 gzip——原样交还给调用方，跟以前 gzip.decompress 报错时一样，
    而不是把前半截当成完整内容。"""
    out = bytearray()
    rest = data
    while rest:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out += d.decompress(rest, max_bytes + 1 - len(out))
        except zlib.error:
            return data
        if len(out) > max_bytes or d.unconsumed_tail:
            raise urllib.error.URLError(f"解压后超过 {max_bytes // (1024 * 1024)} MB，不下载")
        if not d.eof:
            return data
        rest = d.unused_data.lstrip(b"\0")  # 有些服务端会在成员之间补零
        if not rest.startswith(b"\x1f\x8b"):
            # 后面不是下一段 gzip（换行、填充之类的尾巴）：已经解开的就是全部内容
            break
    return bytes(out)



# 给 summit/pipeline.py 这类在别处直接发请求的代码用，走同一套公网/大小检查
http_get = _http_get

def _guess_lang(text: str) -> str:
    """没有明确语言标注时的兜底：中文字符占比过半就当中文，否则当英文——
    只用来决定文字记录里"字幕来源"那行怎么措辞，不影响实际内容。"""
    if not text:
        return "en"
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    return "zh" if cjk / max(len(text), 1) > 0.15 else "en"


_PARA_BLOCK_TAGS = ("p", "h1", "h2", "h3", "h4", "li", "pre", "blockquote", "tr")


def _html_to_paragraphs(body_html: str) -> list[tuple[float, str]]:
    """按文档顺序提取文本块；保留嵌套块之间的文字，不重复统计子块。小标题（h1-h4）写成「**标题**」。"""
    soup = BeautifulSoup(body_html, "lxml")
    for junk in soup.find_all(["script", "style", "noscript", "template", "nav"]):
        junk.decompose()
    paragraphs: list[tuple[float, str]] = []

    def walk(tag, in_block=False):
        active = in_block or tag.name in _PARA_BLOCK_TAGS
        pieces = []

        def flush():
            text = re.sub(r"\s+", " ", " ".join(pieces)).strip()
            pieces.clear()
            if text:
                if tag.name in ("h1", "h2", "h3", "h4"):
                    text = f"**{text}**"   # 小标题整行加粗：_block_plain、_is_box_heading、手机 Markdown.swift 都按这个认
                paragraphs.append((0.0, text))

        if tag.name == "pre":
            pieces.append(tag.get_text(" ", strip=True))
        else:
            for child in tag.children:
                if isinstance(child, Comment):
                    continue
                name = getattr(child, "name", None)
                if name and (name in _PARA_BLOCK_TAGS or child.find(_PARA_BLOCK_TAGS) is not None):
                    flush()
                    walk(child, active)
                elif active:
                    pieces.append(child.get_text(" ", strip=True) if name else str(child))
        flush()

    walk(soup)
    if not paragraphs:
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
        if text:
            paragraphs.append((0.0, text))
    return paragraphs


def _substantial_paragraphs(body_html: str) -> Optional[list[tuple[float, str]]]:
    paragraphs = _html_to_paragraphs(body_html)
    if not paragraphs or sum(len(t) for _, t in paragraphs) < _MIN_PLAIN_BODY_LEN:
        return None
    return paragraphs


# 很多网站的"相关文章/猜你喜欢"这类推荐区块，是直接嵌在 <article> 标签内部
# 的（不是页面级侧边栏），选正文容器时会被一起选进来——读起来像是这篇文章
# 自己写的内容，连标题、简介一起被当成"正文"喂给摘要模型，实际上跟这篇
# 文章毫无关系（是网站自己推荐的其它文章）。
_RELATED_CONTENT_HEADING_RE = re.compile(
    r"^(related( (content|articles|posts|reading|stories))?|"
    r"recent (articles|posts|stories)|"
    r"you (might|may) also like|more (from|stories|articles|news)|"
    r"read (more|next)|keep reading|up next|"
    r"相关(文章|阅读|推荐|内容|新闻)|猜你喜欢|延伸阅读|推荐阅读|你可能还喜欢)$",
    re.IGNORECASE,
)


def _strip_related_content_sections(container) -> None:
    """按常见的推荐区块标题文字（"Related content"/"猜你喜欢"之类）找到这类
    区块，把标题所在的最近语义容器（section/aside，找不到就用标题的直接父
    元素）整块摘掉，剩下内容原地保留、顺序不变。
    标题不在 section/aside 里、前面还有正文（WordPress 把「Related posts」直接写在 .entry-content 里，johndcook.com）：
    只摘标题和紧跟的那个列表（ul/ol/div/nav），不摘父元素——不然整篇正文一起没了。"""
    for heading in container.find_all(["h1", "h2", "h3", "h4"]):
        if heading.decomposed:
            continue
        text = heading.get_text(strip=True)
        if not text or not _RELATED_CONTENT_HEADING_RE.match(text):
            continue
        section = heading.find_parent(["section", "aside"])
        if (section is None or section is container) and heading.parent is not container \
                and any(getattr(s, "name", None) and s.get_text(strip=True) for s in heading.previous_siblings):
            block = heading.find_next_sibling()
            if block is not None and block.name in ("ul", "ol", "div", "nav"):
                block.decompose()
            heading.decompose()
            continue
        target = section if (section is not None and section is not container) else heading.parent
        if target is not None and target is not container:
            target.decompose()


def _html_soup(raw: bytes) -> BeautifulSoup:
    """原始字节直接交给 BeautifulSoup，让它按 BOM / <meta charset> 探测编码。
    之前一律按 UTF-8 解码，GBK/Big5 的站点（国内不少资讯站还是 gb2312）整篇变成 �，
    而且长度照样够、会当正文喂给模型并永久缓存。"""
    return BeautifulSoup(raw, "lxml")


_SHORT_ARTICLE_RECHECK = 500


def _select_article_container(soup: BeautifulSoup):
    """网页正文的容器选择，两处调用（fetch_generic_article_entry 和
    _fetch_generic_article_paragraphs）共用同一份逻辑——挑到正文容器之后，
    顺手把"相关文章"这类混进来的推荐区块摘掉，不然两边都得各自处理一遍。"""
    article = soup.select_one("article")
    if article is not None:
        _strip_related_content_sections(article)
        art_paras = _substantial_paragraphs(str(article))
        art_len = sum(len(t) for _, t in art_paras) if art_paras else 0
        if art_paras and art_len >= _SHORT_ARTICLE_RECHECK:
            return article
        # 有的站正文放在 <main> 里，页面上的 <article> 只是"相关文章"小卡片（DeepMind Blog）
        # 或侧边栏赞助广告（aibusiness：180 字广告卡片，9,000 字正文在 <main> 里）。
        main = soup.select_one("main, [role='main']")
        if main is not None:
            _strip_related_content_sections(main)
            main_paras = _substantial_paragraphs(str(main))
            main_len = sum(len(t) for _, t in main_paras) if main_paras else 0
            if main_paras and (not art_paras or (main not in article.parents and main_len >= art_len * 3)):
                return main
        return article

    main = soup.select_one("main, [role='main']")
    if main is not None:
        _strip_related_content_sections(main)
        return main

    primary = soup.select_one("#primary, #main-content, #content")
    if primary is not None:
        _strip_related_content_sections(primary)
        if _substantial_paragraphs(str(primary)) or (
            primary.get("id") == "primary" and soup.select_one("#secondary") is not None
        ):
            return primary

    body = soup.body
    if body is not None:
        _strip_related_content_sections(body)
    return body


# --------------------------------------------------------------------------
# RSS / Atom
# --------------------------------------------------------------------------


def is_rss_url(url: str) -> bool:
    """启发式判断链接本身像不像 RSS/Atom 源（而不是网站首页）。这里宁可漏判
    也不要误判——误判会导致 fetch_playlist 走错分支、给出误导性的报错。真正
    权威的判断是 fetch_rss_playlist 里 feedparser 解析后有没有 entries。"""
    path = urllib.parse.urlparse(url).path.lower()
    return path.endswith((".xml", ".rss")) or path.endswith(("/rss", "/feed", "/atom", "/rss/", "/feed/"))


RSS_TIMEOUT = 20
_SUMMARY_FEED_MIN_ENTRIES = 3
_SUMMARY_FEED_MEDIAN_MAX = 800
_SUMMARY_FEED_ITEM_MAX = 1500
# 每批最多这么多篇去文章页补抓全文。两条补抓的路共用这一个名额（2026-12-01 定）：
# 摘要源（rss_summary_only）和「末尾像节选」（_is_feed_excerpt）。
# 名额在处理时发（fulltext_batch）：按这一批实际处理、真要去文章页的条目算。读到缓存的、没处理的条目不占。
# 「一批」：订阅批次（tracking.run_batch）里的一个订阅、一次下载任务（pipeline.process_job）、链接导入里的一个链接。
# 名额用完后的条目不去文章页，用 feed 里的内容（同取不到全文时：节选去掉「appeared first on」那句）。
SUMMARY_FULLTEXT_PER_BATCH = 10


class _FulltextQuota:
    def __init__(self, limit: int):
        self.left = limit
        self.lock = threading.Lock()

    def take(self) -> bool:
        with self.lock:
            if self.left <= 0:
                return False
            self.left -= 1
            return True


# 不在任何一批里（单条重做、转写批次逐条处理）：不限
_fulltext_quota: contextvars.ContextVar[Optional[_FulltextQuota]] = contextvars.ContextVar("fulltext_quota", default=None)


@contextlib.contextmanager
def fulltext_batch(limit: int = SUMMARY_FULLTEXT_PER_BATCH):
    """一批补抓全文的名额：里面最多 limit 次去文章页补抓（按处理的先后发）。也能当装饰器用，每次调用一份新名额。
    contextvars 不会自动带进线程池的工作线程：并发处理的调用方要自己带过去。"""
    token = _fulltext_quota.set(_FulltextQuota(limit))
    try:
        yield
    finally:
        _fulltext_quota.reset(token)


def _take_fulltext_slot() -> bool:
    quota = _fulltext_quota.get()
    return quota is None or quota.take()


def _site_key(url: str) -> str:
    # 只合并 www 别名，不把独立托管的子域（如不同 wordpress.com 博客）当作同站。
    return (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")


_SPONSOR_TITLE_RE = re.compile(r"^\[(?:sponsor|sponsored)\]", re.IGNORECASE)


def fetch_rss_playlist(url: str) -> dict:
    """RSS/Atom 订阅源发现：一次性解析出全部条目。"""
    # 自己下载再交给 feedparser 解析，而不是 feedparser.parse(url)——后者没有超时，
    # 一个卡住的源能让「检查全部订阅」一直挂着。
    # UA 按默认规则（Spark/1.0）。2026-12-03 起不再在 403/406 时退回浏览器 UA：浏览器 UA 只给 mp.weixin.qq.com。
    try:
        raw = _http_get(url, timeout=RSS_TIMEOUT)
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"无法打开该地址（HTTP {e.code}），确认链接本身就是 RSS/Atom 源，而不是网站首页/播客页面"
        ) from e
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"无法打开该地址（{getattr(e, 'reason', e)}）") from e
    feed = feedparser.parse(raw)
    if not feed.entries:
        if getattr(feed, "bozo", 0):
            raise RuntimeError(f"无法解析该 RSS/Atom 地址：{feed.get('bozo_exception') or '格式无法识别'}")
        raise RuntimeError("这个 RSS/Atom 地址里没有找到任何条目")

    channel_title = (feed.feed.get("title") or "").strip() or "Untitled Feed"
    feed_lang = (feed.feed.get("language") or "").strip()[:2] or None

    entries = []
    for idx, e in enumerate(feed.entries, start=1):
        link = e.get("link") or ""
        guid = e.get("id") or link
        if not guid:
            continue
        title = (e.get("title") or f"Untitled-{idx}").strip()
        if _SPONSOR_TITLE_RE.match(title):
            continue   # 赞助广告帖（daringfireball 的「[Sponsor] …」）：不算文章
        entry = {
            "index": idx,
            "id": _stable_id(guid),
            "title": title,
            "duration": 0,
            "url": link or guid,
            "source_type": "rss",
            "is_raw_session": False,
            "rss_content_html": _rss_content_html(e),
            "rss_lang": feed_lang,
        }
        doctime.stamp_entry(entry, _rss_published(e))
        entries.append(entry)

    # 许多媒体和博客的 RSS 只给 120–600 字完整句号收尾的简介（Wired / DeepMind / OpenAI / Google AI / jeffgeerling），
    # 末尾既没有省略号也没有 Read more。整份源中位数很短且条目链接指向本站时，标成摘要源去文章页探查全文；
    # 链评博客（daringfireball）链接指向外站，不会被误标。
    # 标了的条目处理时才去文章页，每批去几篇由 fulltext_batch 的名额管，这里不限
    if len(entries) >= _SUMMARY_FEED_MIN_ENTRIES:
        lens = [sum(len(t) for _, t in _html_to_paragraphs(e["rss_content_html"])) for e in entries]
        median_len = median(lens)
        if median_len <= _SUMMARY_FEED_MEDIAN_MAX:
            feed_site = _site_key(url)
            if feed_site:
                for e, length in zip(entries, lens):
                    if length <= _SUMMARY_FEED_ITEM_MAX and _site_key(e["url"]) == feed_site:
                        e["rss_summary_only"] = True

    return {
        "summit_title": channel_title,
        "playlist_id": _stable_id(url),
        "entries": entries,
        "content_type": "series",
    }


_RSS_ZONE_RE = re.compile(r"(?:[+-]\d{2}:?\d{2}|\b(?:GMT|UTC|UT|[ECMP][SD]T)|Z)\s*$")
_RSS_ZERO_ZONE_RE = re.compile(r"(?:\b(?:GMT|UTC|UT)|Z|[+-]00:?00)\s*$")


def _rss_published(e):
    """条目的发表时间：原文带时刻、带时区的换算成本机时区的时刻；只写了哪天的、写了时刻没写时区的，都只算那天
    （feedparser 没写时刻时补 00:00、没写时区时当 UTC，都不能当真）；正好是 0 时差的 00:00:00 多半是只有日期的源补出来的，
    也只算那天。同手机 Feed.when。"""
    parsed = e.get("published_parsed") or e.get("updated_parsed")
    raw = str(e.get("published") or e.get("updated") or "").strip()
    if not parsed:
        # 带星期、不带时区的（Tue, 19 Nov 2026 21:12:00）feedparser 认不出：只取写着的那天（同手机 Feed.when）
        m = re.search(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{4}) \d{1,2}:\d{2}", raw)
        if not m:
            return None
        month = "JanFebMarAprMayJunJulAugSepOctNovDec".index(m.group(2)) // 3 + 1
        return doctime.parse(f"{m.group(3)}-{month:02d}-{int(m.group(1)):02d}")
    day_only = doctime.parse(f"{parsed.tm_year:04d}-{parsed.tm_mon:02d}-{parsed.tm_mday:02d}")
    if not re.search(r"\d{1,2}:\d{2}", raw) or not _RSS_ZONE_RE.search(raw):
        if raw and not _RSS_ZONE_RE.search(raw):
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw)   # ISO 不带时区：写着的那天
            if m:
                return doctime.parse(m.group(0))
        return day_only
    if _RSS_ZERO_ZONE_RE.search(raw) and re.search(r"\b00:00(?::00)?\b", raw):
        return day_only
    return doctime.from_epoch(calendar.timegm(parsed))


def _rss_publish_date(e) -> Optional[str]:
    """YYYYMMDD（本机时区的那天）。"""
    when = _rss_published(e)
    return doctime.day(when).strftime("%Y%m%d") if when else None


def _rss_content_html(e) -> str:
    # 很多 feed 会把全文塞进 content:encoded（feedparser 解析成 entry.content），
    # 没有就退到 summary/description——podcast 类 feed 这里往往只有几句话的节目简介，
    # 而不是完整转写，fetch_source_text 会据此判断要不要再抓一次文章原页面兜底。
    content_list = e.get("content")
    if content_list:
        parts = [c.get("value", "") for c in content_list if c.get("value")]
        if parts:
            return "\n".join(parts)
    return e.get("summary") or e.get("description") or ""


# --------------------------------------------------------------------------
# Apple Podcast：本身不是独立的内容源，只是播客 RSS 的一个目录/播放器——
# 用 iTunes 公开、不需要鉴权的 Lookup 接口把网址换成真正的 feed 地址，
# 换到之后剩下的处理跟普通播客 RSS 完全一样，不用再单独实现一套。
# --------------------------------------------------------------------------

_APPLE_PODCAST_ID_RE = re.compile(r"/id(\d+)")


def is_apple_podcast_url(url: str) -> bool:
    return "podcasts.apple.com" in urllib.parse.urlparse(url if "://" in url else f"https://{url}").netloc


def fetch_apple_podcast_playlist(url: str) -> dict:
    m = _APPLE_PODCAST_ID_RE.search(url)
    if not m:
        raise RuntimeError("无法从这个 Apple Podcast 链接里识别出节目 id（形如 .../id1234567890）")
    podcast_id = m.group(1)
    lookup_url = f"https://itunes.apple.com/lookup?id={podcast_id}&entity=podcast"
    try:
        data = json.loads(_http_get(lookup_url))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as e:
        raise RuntimeError(f"查询 Apple Podcast 节目信息失败：{e}") from e
    results = data.get("results") or []
    if not results or not results[0].get("feedUrl"):
        raise RuntimeError("这个 Apple Podcast 节目没有提供公开的 RSS 地址，无法导入")
    feed_url = results[0]["feedUrl"]
    playlist = fetch_rss_playlist(feed_url)
    playlist["summit_title"] = results[0].get("collectionName") or playlist["summit_title"]
    return playlist


# --------------------------------------------------------------------------
# 微信公众号：没有官方的"按账号批量取文章列表"接口，只支持贴具体某一篇文章的
# 链接——文章页本身是公开可访问的静态 HTML，不需要登录，正文固定在 #js_content
# 容器里。批量订阅某个账号不在这个函数的能力范围内。
# --------------------------------------------------------------------------


def is_wechat_article_url(url: str) -> bool:
    return "mp.weixin.qq.com/s" in url


_WECHAT_CREATE_TIME_RE = re.compile(r"var\s+oriCreateTime\s*=\s*['\"]?(\d+)['\"]?")


def fetch_wechat_article_playlist(url: str) -> dict:
    """单篇导入：返回结构跟其它来源一样，只是 entries 里永远只有一条。"""
    try:
        raw = _http_get(url)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise RuntimeError(f"无法打开这篇公众号文章（{e}），确认链接完整、未过期，且不需要登录即可查看") from e
    soup = _html_soup(raw)
    html_text = raw.decode(soup.original_encoding or "utf-8", errors="replace")

    content_node = soup.select_one("#js_content")
    if content_node is None:
        raise RuntimeError("没能在页面里找到正文内容，可能链接已失效、被删除，或需要登录才能查看")

    title_node = soup.select_one("#activity-name") or soup.select_one("h1")
    title = title_node.get_text(strip=True) if title_node else "Untitled"
    account_node = soup.select_one("#js_name")
    account_name = account_node.get_text(strip=True) if account_node else "微信公众号"

    entry = {
        "index": 1,
        "id": _stable_id(url),
        "title": title,
        "duration": 0,
        "url": url,
        "source_type": "wechat",
        "is_raw_session": False,
        "wechat_content_html": str(content_node),
    }
    m = _WECHAT_CREATE_TIME_RE.search(html_text)
    if m:
        doctime.stamp_entry(entry, doctime.from_epoch(int(m.group(1))))   # 发文的时刻（秒）

    return {
        "summit_title": account_name,
        "playlist_id": _stable_id(url),
        "entries": [entry],
        "content_type": "series",
    }


# --------------------------------------------------------------------------
# 统一的正文抓取入口：rss/wechat 这类"发现阶段已经拿到、或者能直接拿到全文"的
# 来源，走这里而不是 YouTube 那条下载字幕的路径。
# --------------------------------------------------------------------------


def fetch_source_text(entry: dict, cache_dir: str) -> Optional[dict]:
    """返回 {"paragraphs", "speakers", "speaker_mode", "lang"}；抓不到正文返回 None。
    结果按 id 缓存到本地 json，重跑/补生成时不用再请求一遍。
    """
    source_type = entry.get("source_type")
    entry_meta: dict = {}
    cache_id = entry.get("id") or _stable_id(entry.get("url") or "")
    os.makedirs(cache_dir, exist_ok=True)
    cache_path = os.path.join(cache_dir, f"{cache_id}.{source_type}.json")
    try:
        with open(cache_path, encoding="utf-8") as f:
            cached = json.load(f)
        if (isinstance(cached, dict) and cached.get("paragraphs")
                and not (source_type == "rss" and _rss_excerpt_result(entry, cached["paragraphs"]))):
            # 以前存下的只是订阅源给的节选（_is_feed_excerpt）：不用，下面重新去取全文
            cached["paragraphs"] = [tuple(p) for p in cached["paragraphs"]]
            # 当初处理时从页面里取到的真实标题/日期：轻量检查给的只是从链接推出来的临时值
            for key, value in (cached.pop("entry_meta", None) or {}).items():
                if value:
                    entry[key] = merge_categories(entry.get(key), value) if key == "categories" else value
            if source_type in ("rss", "article"):   # 以前存下的缓存里也带着这些：读出来时一样去掉
                cached["paragraphs"] = _trim_page_chrome(cached["paragraphs"], entry.get("title") or "")
            return cached
    except (OSError, ValueError):
        pass  # 没有缓存，或者缓存写到一半坏了——当没缓存，重新抓

    if source_type == "rss":
        html = entry.get("rss_content_html") or ""
        paragraphs = _substantial_paragraphs(html)
        if paragraphs is None and entry.get("url"):
            # feed 里往往只有摘要（尤其是播客类 feed），全文/详细说明在文章自己的
            # 页面——退一步直接抓文章页正文兜底。
            paragraphs = _fetch_generic_article_paragraphs(entry["url"])
        elif paragraphs and (_is_feed_excerpt(paragraphs, html) or entry.get("rss_summary_only")):
            # 这批补抓全文的名额用完了：不去文章页，用节选，同取不到全文时一样
            url = entry.get("url") or ""
            if url and not _take_fulltext_slot():
                url = ""
            paragraphs = _full_text_for_excerpt(url, paragraphs)
        lang = entry.get("rss_lang") or _guess_lang(" ".join(t for _, t in (paragraphs or [])))
    elif source_type == "wechat":
        paragraphs = _substantial_paragraphs(entry.get("wechat_content_html") or "")
        lang = "zh"
    elif source_type == "article":
        if not entry.get("article_text") and not entry.get("article_content_html") and entry.get("url"):
            # 轻量检查（sitemap 只列链接）拿到的条目还没抓正文，处理时才去抓——
            # 顺带用页面里的真实标题/日期替换掉从链接推出来的临时值。
            try:
                fetched = fetch_generic_article_entry(entry["url"])
            except FetchBlocked:
                raise   # 被网站拦截：原因要带给调用方，不能当成"没有正文"
            except RuntimeError:
                return None
            for key in ("article_text", "article_content_html", "title", "publish_date", "publish_at", "body_url"):
                if fetched.get(key):
                    entry[key] = fetched[key]
            if fetched.get("categories"):
                # 列表页带来的分类在前，文章页上的接在后面，不重复
                entry["categories"] = merge_categories(entry.get("categories"), fetched["categories"])
            entry_meta = {k: entry.get(k) for k in ("title", "publish_date", "publish_at", "categories", "body_url")
                          if fetched.get(k)}
        if entry.get("article_text"):
            # PDF 抽出来的是纯文本，不是 HTML，没有标签可供 _substantial_paragraphs
            # 那套按 <p>/<hN> 抠段落的逻辑用——按空行分段，跟 render_transcript_md
            # 那边"没有真实时间戳的纯文本"走的是同一种呈现方式。
            paragraphs = [
                (0.0, re.sub(r"\s+", " ", p).strip())
                for p in re.split(r"\n\s*\n", entry["article_text"]) if p.strip()
            ]
            if not paragraphs or sum(len(t) for _, t in paragraphs) < _MIN_PLAIN_BODY_LEN:
                paragraphs = None
        else:
            paragraphs = _substantial_paragraphs(entry.get("article_content_html") or "")
        lang = _guess_lang(" ".join(t for _, t in (paragraphs or [])))
    else:
        return None

    if not paragraphs:
        return None

    if source_type in ("rss", "article"):
        paragraphs = _trim_page_chrome(paragraphs, entry.get("title") or "") or paragraphs
    result = {"paragraphs": paragraphs, "speakers": None, "speaker_mode": None, "lang": lang}
    atomic.write_json(cache_path, {**result, "entry_meta": entry_meta} if entry_meta else result)
    return result


def fetch_source_article(entry: dict, cache_dir: str, *, strict_fetch: bool = False,
                         refresh: bool = False, no_fetch: bool = False) -> Optional[dict]:
    """信息文章写成剪藏写法用的正文：返回 {"markdown", "images", "lang", "paragraphs", "speakers", "speaker_mode"}；
    抓不到正文返回 None。markdown 里图片已是最终写法 ![](attachments/<16hex>.<扩展名>)，images 是 {本地名: 原图地址}
    （core/html_markdown.to_article；这里不下图）。
    分支同 fetch_source_text：够不够当正文、是不是节选、换不换全文，照旧用段落函数判断
    （_substantial_paragraphs、_is_feed_excerpt、_full_text_for_excerpt 的规则），定下用哪份 HTML 以后再转 Markdown；
    开头重复的标题、末尾的订阅框按 Markdown 块的纯文字算出切点再整块去掉（_trim_markdown_chrome）。
    缓存跟 fetch_source_text 同一个文件，多存 markdown、images；以前存的没有这两项的重新抓。
    FetchBlocked、PageGone 原样往外抛。
    strict_fetch=True（信息跟进的 Medium 预告）：RSS 条目去文章页时出的错都往外抛（FetchBlocked、PageGone、URLError），
    不退回 feed 里的节选、也不当成没有正文。
    no_fetch=True（信息跟进收下的 Substack 付费文章）：RSS 条目只用 feed 里的正文，不去文章页、不占补全文的名额。
    refresh=True（阅读页的「重新抓取」，core/clip_capture）：不读也不写缓存、联网重抓。重抓的结果还要过调用方的检查
    （节选、会员预告、变短），没过的不能把缓存里原来的好全文换掉；缓存目录也不建。"""
    source_type = entry.get("source_type")
    entry_meta: dict = {}
    cache_id = entry.get("id") or _stable_id(entry.get("url") or "")
    if not refresh:
        os.makedirs(cache_dir, exist_ok=True)
    cache_path = os.path.join(cache_dir, f"{cache_id}.{source_type}.json")
    try:
        cached = None
        if not refresh:   # 重新抓取：不读缓存
            with open(cache_path, encoding="utf-8") as f:
                cached = json.load(f)
        if (isinstance(cached, dict) and cached.get("paragraphs") and isinstance(cached.get("markdown"), str)
                and cached["markdown"].strip() and isinstance(cached.get("images"), dict)
                and not (source_type == "rss" and _rss_excerpt_result(entry, cached["paragraphs"]))):
            cached["paragraphs"] = [tuple(p) for p in cached["paragraphs"]]
            for key, value in (cached.pop("entry_meta", None) or {}).items():
                if value:
                    entry[key] = merge_categories(entry.get(key), value) if key == "categories" else value
            return cached
    except (OSError, ValueError):
        pass  # 没有缓存、缓存坏了：重新抓

    url = entry.get("url") or ""
    body: Optional[dict] = None
    if source_type == "rss":
        html = entry.get("rss_content_html") or ""
        paragraphs = _substantial_paragraphs(html)
        if paragraphs is None and url and not no_fetch:
            body = _fetch_generic_article_body(url, raise_network=strict_fetch)
        elif paragraphs and not no_fetch and (_is_feed_excerpt(paragraphs, html) or entry.get("rss_summary_only")):
            body = _full_body_for_excerpt(url, paragraphs, html, fetch=bool(url) and _take_fulltext_slot(),
                                          strict=strict_fetch)
        elif paragraphs:
            body = {"paragraphs": paragraphs, "html": html, "base": url}
        lang = entry.get("rss_lang") or _guess_lang(" ".join(t for _, t in ((body or {}).get("paragraphs") or [])))
    elif source_type == "wechat":
        html = entry.get("wechat_content_html") or ""
        paragraphs = _substantial_paragraphs(html)
        body = {"paragraphs": paragraphs, "html": html, "base": url} if paragraphs else None
        lang = "zh"
    elif source_type == "article":
        if not entry.get("article_text") and not entry.get("article_content_html") and url:
            try:
                fetched = fetch_generic_article_entry(url)
            except FetchBlocked:
                raise
            except RuntimeError:
                return None
            for key in ("article_text", "article_content_html", "title", "publish_date", "publish_at", "body_url"):
                if fetched.get(key):
                    entry[key] = fetched[key]
            if fetched.get("categories"):
                entry["categories"] = merge_categories(entry.get("categories"), fetched["categories"])
            entry_meta = {k: entry.get(k) for k in ("title", "publish_date", "publish_at", "categories", "body_url")
                          if fetched.get(k)}
        if entry.get("article_text"):
            paragraphs = [(0.0, re.sub(r"\s+", " ", p).strip())
                          for p in re.split(r"\n\s*\n", entry["article_text"]) if p.strip()]
            if not paragraphs or sum(len(t) for _, t in paragraphs) < _MIN_PLAIN_BODY_LEN:
                paragraphs = None
            body = {"paragraphs": paragraphs, "text": entry["article_text"]} if paragraphs else None
        else:
            html = entry.get("article_content_html") or ""
            paragraphs = _substantial_paragraphs(html)
            body = {"paragraphs": paragraphs, "html": html, "base": entry.get("body_url") or url} if paragraphs else None
        lang = _guess_lang(" ".join(t for _, t in ((body or {}).get("paragraphs") or [])))
    else:
        return None

    if not body or not body.get("paragraphs"):
        return None
    title = entry.get("title") or ""
    paragraphs = body["paragraphs"]
    markdown, images = _body_markdown(body, title)
    if source_type in ("rss", "article"):
        paragraphs = _trim_page_chrome(paragraphs, title) or paragraphs
        markdown = _trim_markdown_chrome(markdown, title, blog=_markdown_is_web(body))
    images = {k: v for k, v in images.items() if f"]({k})" in markdown}   # 切掉的块里的图不记
    result = {"paragraphs": paragraphs, "markdown": markdown, "images": images,
              "speakers": None, "speaker_mode": None, "lang": lang}
    if not refresh:   # 重新抓取不写缓存（见上）
        atomic.write_json(cache_path, {**result, "entry_meta": entry_meta} if entry_meta else result)
    if body.get(FULLTEXT_SKIPPED_KEY):
        result[FULLTEXT_SKIPPED_KEY] = True   # 写完缓存再带上：不进缓存
    return result


def _full_body_for_excerpt(url: str, excerpt: list, html: str, *, fetch: bool = True, strict: bool = False) -> dict:
    """同 _full_text_for_excerpt 的规则，带着正文：文章页抠出来的比节选长 1.5 倍以上用文章页的；
    不然用节选，去掉「appeared first on」那句（drop_appeared）。
    fetch=False（这批名额用完）：不去文章页，直接用节选，带上 FULLTEXT_SKIPPED_KEY。
    strict=True：文章页没取到（被拦截、页面不在、网络出错）时把错抛出去，不退回节选。"""
    full = None
    if url and fetch:
        try:
            full = _fetch_generic_article_body(url, raise_network=strict)
        except (FetchBlocked, PageGone):
            if strict:
                raise
            full = None
    size = sum(len(t) for _, t in excerpt)
    if full and sum(len(t) for _, t in full["paragraphs"]) >= size * _FULL_TEXT_MIN_RATIO:
        return full
    kept = [p for p in excerpt if not re.search(_APPEARED_RE, p[1], re.IGNORECASE)]
    body = {"paragraphs": kept or excerpt, "html": html, "base": url, "drop_appeared": bool(kept)}
    if url and not fetch:
        body[FULLTEXT_SKIPPED_KEY] = True
    return body


# fetch_source_article 的结果上的这一项：这批补抓名额用完，没去文章页，正文是 feed 里的节选。不写进缓存
FULLTEXT_SKIPPED_KEY = "fulltext_skipped"


# ---------------------------------------------------------------- Medium 会员文章（信息跟进收文章、阅读页重新抓取共用）

MEMBER_ONLY_NOTE = "Medium 会员文章：订阅源里只有一句简介，全文要会员登录才能看，取不到。不再列进新内容"
# 不登录打开会员文章，文章页给的是预告：正文最前面一块是这句（后面几段正文，再往后要登录）
_MEMBER_PREVIEW_MARK = "member-only story"


def medium_entry(entry: dict) -> bool:
    """Medium 订阅源里的一条：medium.com、*.medium.com，或者链接带 Medium 订阅源的标记（?source=rss-…）。"""
    if entry.get("source_type") != "rss":
        return False
    url = entry.get("url") or ""
    parts = urllib.parse.urlparse(url)
    host = (parts.hostname or "").lower()
    # Medium 自有域名的刊物（pub.towardsai.net 这类）：链接带 ?source=rss-…。只认 source 这个参数，utm_source 不算
    from_feed = any(v.startswith("rss-") for v in urllib.parse.parse_qs(parts.query).get("source", []))
    return host == "medium.com" or host.endswith(".medium.com") or from_feed


def medium_teaser_only(entry: dict) -> bool:
    """Medium 的订阅源：免费文章带全文，会员文章只带简介——一句话，或者一段末尾像节选的预告。"""
    if not medium_entry(entry):
        return False
    html = entry.get("rss_content_html") or ""
    paras = _substantial_paragraphs(html)
    return paras is None or _is_feed_excerpt(paras, html)


def medium_member_only(entry: dict, got: Optional[dict]) -> bool:
    """fetch_source_article 的结果 got 仍是会员文章的预告（Medium 的一条）：
    - feed 里只有简介（medium_teaser_only），抠出的正文仍是那段简介（_rss_excerpt_result）——信息跟进收文章用的认法；
    - 或者文章页给的是不登录看到的预告：正文第一块是「Member-only story」。"""
    if not got or not medium_entry(entry):
        return False
    if medium_teaser_only(entry) and _rss_excerpt_result(entry, got.get("paragraphs") or []):
        return True
    from core import clip_compose
    blocks = [b for b in clip_compose.markdown_blocks(got.get("markdown") or "") if b.strip()]
    return bool(blocks) and _block_plain(blocks[0]).strip("* ").lower() == _MEMBER_PREVIEW_MARK


# ---------------------------------------------------------------- Substack 付费文章（信息跟进收文章用；阅读页重新抓取不用）

PAID_ONLY_NOTE = "付费文章：订阅源里只有前半篇，全文要付费订阅才能看。不再列进新内容"


def _norm_link(url: str) -> str:
    """比较链接用：去掉查询串、片段和末尾斜杠，主机小写。"""
    parts = urllib.parse.urlparse((url or "").strip())
    return f"{(parts.hostname or '').lower()}{parts.path.rstrip('/')}"


def substack_paid_teaser(entry: dict) -> bool:
    """Substack 订阅源里的付费文章：feed 里只有前半篇，结尾是一个只含「Read more」的段落，链接指向这一条自己。
    只认 Substack（主机是 substack.com、*.substack.com，或 HTML 里有 substackcdn.com 的自定义域名）；其它网站结尾的「Read more」不算。"""
    if entry.get("source_type") != "rss":
        return False
    url = entry.get("url") or ""
    html = entry.get("rss_content_html") or ""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not (host == "substack.com" or host.endswith(".substack.com") or "substackcdn.com" in html):
        return False
    html = html.rstrip()
    if not html or not url:
        return False
    soup = BeautifulSoup(html, "html.parser")
    # 最后一个块：顶层最后一个带内容的节点
    last = None
    for node in reversed(list(soup.contents)):
        if getattr(node, "name", None) is None:
            if str(node).strip():
                return False   # 末尾是裸文字，不是一个 <p>
            continue
        last = node
        break
    return last is not None and _is_read_more_block(last, url)


def _is_read_more_block(block, url: str) -> bool:
    """一块是不是「只含一个 Read more 链接、指向 url 的 <p>」。"""
    if getattr(block, "name", None) != "p":
        return False
    links = block.find_all("a")
    if len(links) != 1:
        return False
    link = links[0]
    # 段落里只有这个链接：去掉链接文字后不剩别的字
    if block.get_text("", strip=True) != link.get_text("", strip=True):
        return False
    if link.get_text(" ", strip=True).strip().lower() != "read more":
        return False
    return _norm_link(link.get("href") or "") == _norm_link(url)


def strip_paid_tail(html: str, url: str) -> str:
    """去掉付费文章订阅源 HTML 末尾那个「Read more」段（指向 url 自己的那一块，同 substack_paid_teaser 的认法）。
    末尾不是这样一块就原样返回。"""
    soup = BeautifulSoup(html or "", "html.parser")
    for node in reversed(list(soup.contents)):
        if getattr(node, "name", None) is None and not str(node).strip():
            continue
        if _is_read_more_block(node, url):
            node.decompose()
            return str(soup).rstrip()
        break
    return html


# 一个订阅里付费文章多到什么程度就整个订阅都不收：这次检查拿到的条目里最新的 PAID_SAMPLE 条，付费的占 PAID_SKIP_RATIO 以上
PAID_SAMPLE = 20
PAID_SAMPLE_MIN = 10   # 参与比例计算的条目不到这么多：样本太小，一律算「付费少」（收下），不整个订阅跳过
PAID_SKIP_RATIO = 0.5


def paid_mostly(entries: list[dict]) -> bool:
    """订阅里付费文章「很多」：发表日期最新的最多 PAID_SAMPLE 条（日期一样、没有日期的保持源里的先后），
    substack_paid_teaser 为真的比例 ≥ PAID_SKIP_RATIO。样本不到 PAID_SAMPLE_MIN 条是假。"""
    rows = sorted((e for e in entries if isinstance(e, dict)), key=lambda e: str(e.get("publish_date") or ""), reverse=True)[:PAID_SAMPLE]
    return len(rows) >= PAID_SAMPLE_MIN and sum(1 for e in rows if substack_paid_teaser(e)) >= len(rows) * PAID_SKIP_RATIO


_APPEARED_RE = r"(appeared first on|first appeared on)"


_RAW_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>[\s\S]*?</\1\s*>", re.IGNORECASE)


def _body_markdown(body: dict, title: str) -> tuple[str, dict]:
    """定下的正文 → (Markdown, {本地名: 原图地址})。PDF 文字按段落空行分开；网页走 html_markdown.to_article。
    转出来的字比段落函数抠出来的少很多（markdown_lost_text：丢了一节）就退回段落文字，不让正文悄悄少一块。"""
    if "html" not in body:
        return plain_markdown(body["paragraphs"]), {}
    from core import clip_compose, html_markdown
    # 先剥离 <script>/<style> 原始块，避免内联 JS 中的 `<` / 标签片段（如 TechRepublic）干扰正则版转换器的跳标签深度。
    clean_html = _RAW_SCRIPT_STYLE_RE.sub("", body["html"])
    got = html_markdown.to_article(clean_html, body.get("base") or "", title, whole=True)
    markdown, images = got["markdown"].strip("\n"), dict(got["images"])
    if body.get("drop_appeared"):
        markdown = "\n\n".join(b for b in clip_compose.markdown_blocks(markdown)
                                if not re.search(_APPEARED_RE, _block_plain(b), re.IGNORECASE))
    if markdown_lost_text(markdown, body["paragraphs"]):
        body[_PLAIN_FALLBACK_KEY] = True   # 退回段落文字：<pre> 的内容不再是代码块，调用方不跑博客规则
        return plain_markdown(body["paragraphs"]), {}
    return markdown, images


_PLAIN_FALLBACK_KEY = "markdown_from_paragraphs"


def _markdown_is_web(body: dict) -> bool:
    """正文 Markdown 是网页转出来的（不是 PDF 文字，也不是转换丢字后退回的段落文字）：才跑博客杂项规则。"""
    return "html" in body and not body.get(_PLAIN_FALLBACK_KEY)


def plain_markdown(paragraphs: list) -> str:
    """段落函数的结果当 Markdown：一段一块。"""
    return "\n\n".join(t for _, t in paragraphs)


MARKDOWN_KEEP_RATIO = 0.6   # 转出来的字不到段落函数那份的六成：当转换丢了内容


def _letters(s: str) -> int:
    return len(re.sub(r"[\s*_#>`|~\-]", "", s))


def markdown_lost_text(markdown: str, paragraphs: list) -> bool:
    """转出来的 Markdown（去掉图片、链接地址、排版符号）比段落函数抠出来的字（判断够不够当正文、是不是节选用的那份）
    少到不足 MARKDOWN_KEEP_RATIO：转换丢了一块。段落函数只收常见文本块（p、h1-4、li、pre、blockquote、tr），正常转换后字数接近或更多。"""
    want = sum(_letters(str(t)) for _, t in paragraphs)
    got = sum(_letters(_block_plain(b)) for b in markdown.split("\n\n"))
    return want > 0 and got < want * MARKDOWN_KEEP_RATIO


def _block_plain(block: str) -> str:
    """一个 Markdown 块的纯文字（切页面杂项用，对应段落函数里的一段）：去掉图片，链接只留文字，
    标题写成「**标题**」（_html_to_paragraphs 对小标题的写法），空白并成一个空格。"""
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", block)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip()
    m = re.match(r"^#{1,6} (.+)$", t)
    if m:
        t = "**" + m.group(1).replace("**", "").strip() + "**"
    return t


def _trim_markdown_chrome(markdown: str, title: str, *, blog: bool = True) -> str:
    """_trim_page_chrome 用在 Markdown 上：在各块（clip_compose.markdown_blocks，代码块是一整块）的纯文字上算出去掉哪些，
    再整块去掉。没有字的块（只有图片）和代码块不参与判断（段落函数里也没有它们）；开头去掉的只是重复标题那一块，
    末尾从订阅框那一块起到结尾都去掉——要去掉的那一截里有代码块就不切（订阅框不会带代码）。
    blog=False（正文不是网页转来的，如 PDF 文字）：不跑博客杂项规则（_trim_blog_chrome），只去重复标题和订阅框。
    最后都过一遍格式规整（_fix_heading_links）。"""
    from core import clip_compose
    blocks = clip_compose.markdown_blocks(markdown)
    code = {i for i, b in enumerate(blocks) if clip_compose._is_fence(b.split("\n", 1)[0]) or "\n```" in b}
    proj = [(i, t) for i, t in ((i, _block_plain(b)) for i, b in enumerate(blocks)) if t and i not in code]
    if not proj:
        return markdown
    kept = _trim_page_chrome(proj, title, blog=blog)
    if not kept:
        return _fix_heading_links(markdown)
    kept_ids = {i for i, _ in kept}
    drop = {i for i, _ in proj if i not in kept_ids}
    last = kept[-1][0]
    if last != proj[-1][0]:
        first_cut = next(i for i, _ in proj if i > last)   # 正文最后一段和页脚之间的图留着
        tail = set(range(first_cut, len(blocks)))
        if tail & code:
            drop -= tail          # 要切的一截里有代码块：末尾不切（开头、中间零散的照去）
        else:
            drop |= tail          # 末尾切掉的那一截里只有图片的块一起去掉
    out = "\n\n".join(b for i, b in enumerate(blocks) if i not in drop) if drop else markdown
    return _fix_heading_links(out)


_FN_BACKLINK_RE = re.compile(r"\s*\[(?:↩︎?|↩︎|\^)\]\([^)\s]*#[^)\s]*\)")
# 小标题整行是链接、网址带 #：链接文字以 # 开头，或者 # 后面那段就是文字本身（「## [First Day](…#first-day)」），才算指向本页
_ANCHOR_HEADING_RE = re.compile(r"^(#{1,6}) \[(#)?\s*(.+?)\]\([^)\s]*#([^)\s]*)\)\s*$")


def _slug(s: str) -> str:
    return re.sub(r"[\W_]+", "", urllib.parse.unquote(s).replace("**", "")).casefold()
_BOLD_HEADING_RE = re.compile(r"^(#{1,6}) \*\*(.+?)\*\*\s*$")
_BOLD_BREAK_HEAD_RE = re.compile(r"^\*\*([^*\n]{1,80}?)\s*\n\*\*(?=\S)")


def _fix_heading_links(markdown: str) -> str:
    """转出来的正文再规整一遍格式（代码块不动）：
    - 小标题整行是指向本页锚点的链接（「### [#Strap options](…#strap-options)」）：只留文字；
    - 小标题整行加粗（「### **Sponsors**」）：去掉加粗；
    - 加粗小标题和正文挤在一段、粗体跨行（「**Blowback  ⏎**For whatever…」）：拆成小标题一段、正文一段；
    - 脚注末尾跳回正文的「[↩](…#fnref-1)」：存进笔记库以后点了没用，去掉；
    - 每段末尾多出来的空格（网页的 <br>）去掉。"""
    from core import clip_compose
    out = []
    for b in clip_compose.markdown_blocks(markdown):
        if clip_compose._is_fence(b.split("\n", 1)[0]) or "\n```" in b:
            out.append(b)
            continue
        b = _FN_BACKLINK_RE.sub("", b)
        m = _ANCHOR_HEADING_RE.match(b)
        if m and (m.group(2) or _slug(m.group(3)) == _slug(m.group(4))):
            b = f"{m.group(1)} {m.group(3).strip()}"
        m = _BOLD_HEADING_RE.match(b)
        if m and "**" not in m.group(2):
            b = f"{m.group(1)} {m.group(2).strip()}"
        m = _BOLD_BREAK_HEAD_RE.match(b)
        if m:
            out.append(f"**{m.group(1).strip()}**")
            b = b[m.end():]
        out.append(b.rstrip())
    return "\n\n".join(x for x in out if x.strip())


# 文章页抠出来的正文常带两样不是正文的东西：开头把标题又写一遍；末尾一块「订阅我们的通讯」
# （THE DECODER：「Already a subscriber? Sign in」「The Decoder newsletter」……「Free and weekly. Unsubscribe any time.」）。
_NEWSLETTER_RE = re.compile(
    r"\bunsubscribe\b|already a subscriber|(sign up for|subscribe to|join) (our|the) (\w+ )?newsletter|no spam\b",
    re.IGNORECASE)
_CHROME_TAIL_SCAN = 8      # 只在末尾这么多段里找订阅框
_CHROME_LINE_MAX = 160     # 订阅框里的话都短；比这长的一段当正文，不切



def _same_title(text: str, title: str) -> bool:
    norm = lambda x: re.sub(r"[\W_]+", "", x).casefold()   # noqa: E731
    return bool(norm(title)) and norm(text) == norm(title)   # 标题全是标点、表情时不比


_BOX_HEADING_MAX = 2   # 订阅框前面最多往前收这么多行小标题：收多了会吃掉正文末尾的章节列表、要点列表


def _is_box_heading(text: str) -> bool:
    """像订阅框自己的小标题：整行加粗（**…**），或者全是大写的站名（「THE DECODER+」）。普通的短句不算。"""
    raw = text.strip()
    t = raw.strip("*").strip()
    if not 0 < len(t) <= 80 or t[-1] in ".!?。！？:：":
        return False
    bold = raw.startswith("**") and raw.endswith("**")
    shout = any(ch.isalpha() for ch in t) and not any(ch.islower() for ch in t) and t.isascii()
    return bold or shout


def _trim_page_chrome(paragraphs: list, title: str, *, blog: bool = False) -> list:
    """去掉开头重复的标题、末尾的订阅框。订阅框：末尾几段里第一句带「订阅/退订」字样的那段起，
    到结尾全是短句，才整块去掉；中间夹着长段落就不动。
    blog=True（只有 _trim_markdown_chrome 传，网页转出来的 Markdown）：再按博客常见的页面杂项收一遍（_trim_blog_chrome）。
    段落那条路不传：段落里分不出哪段来自 <pre>，PDF 文字也走这里，读缓存时还会再切一次。"""
    out = list(paragraphs)
    if len(out) > 1 and _same_title(str(out[0][1]), title):
        out = out[1:]
    start = max(0, len(out) - _CHROME_TAIL_SCAN)
    first = next((i for i in range(start, len(out)) if _NEWSLETTER_RE.search(str(out[i][1]).strip())), None)
    if first is not None and all(len(str(p[1]).strip()) <= _CHROME_LINE_MAX for p in out[first:]):
        # 订阅框自己的小标题在那一句前面（「THE DECODER+」「**AI News Without the Hype – Curated by Humans**」）：
        # 紧挨着的最多两行、而且确实像小标题的，一起去掉
        floor = max(start, first - _BOX_HEADING_MAX)
        while first > floor and _is_box_heading(str(out[first - 1][1])):
            first -= 1
        if first > 0:
            out = out[:first]
    return _trim_blog_chrome(out, title) if blog else out


# ---- 博客页面上的杂项（2026-12-03 按 HN 热门博客 92 个源各抓两篇整理）。只用在网页转出来的 Markdown 上（代码块不参与）。
# 开头：日期行、站名/作者名、「Posted on …」「by kqr, published …」——只看从第一段起连着的几段，整段短、没有句号；
# 末尾：从页脚标记那一段起到结尾。标记分两档——
#   强：「Related posts」「Buy me a coffee?」「Leave a comment」「The post … appeared first on」这类正文里几乎不会整段出现的：
#       在后 60% 的段落里、切掉的字不超过全篇 65%、那一截里没有超过 1500 字的段；
#   弱：「Comments」「Related」「Like this:」「About the author」「© 2024 …」这类正文里也会出现的：
#       只在最后 6 段里（也要在后 40%），后面每段都短（不超过 160 字，链接列表可以长），后面也没有别的小标题；
# 任何位置：只有「Subscribe now」「Share」「Your browser does not support the video tag.」、内嵌 SVG 源码的那一段。
_MONTH = (r"(?:january|february|march|april|may|june|july|august|september|october|november|december"
          r"|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?")
_DATE_RE = re.compile(
    rf"\b(?:{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}|\d{{1,2}}\s+{_MONTH},?\s+\d{{4}}|{_MONTH},?\s+\d{{4}}"
    r"|\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
_DATE_ONLY_RE = re.compile(rf"^(?:(?:posted|published|updated)(?: on)?\s+)?(?:{_DATE_RE.pattern})$", re.IGNORECASE)
_META_LINE_RE = re.compile(r"^(?:posted (?:on|by)\b|published\b|by [\w .'-]{1,40},? published\b|tags:|on under$)",
                           re.IGNORECASE)
_META_REST_RE = re.compile(r"^(?:at \d{1,2}:\d{2}(?:\s*[ap]m)?)?\s*(?:tags?\b.*)?$", re.IGNORECASE)
_META_MAX = 80        # 日期行、署名行都短
_META_REST_WORDS = 3  # 日期之外最多还有这么多个词（「Retro Computing」「/ 230 books」）
_META_SCAN = 4        # 只在开头这么多段里找
_FOOTER_STRONG_HEADING_RE = re.compile(
    r"^(?:related (?:posts|reads|stories\b.*|articles)|you (?:might|may) also (?:like|enjoy)|\d+ comments?"
    r"|\d+ thoughts on .+|leave a (?:comment|reply)|share this (?:post|article)(?: on.*)?|buy me a coffee\??"
    r"|upcoming appearances)\s*[:：]?(?:\s*\(permalink\))?$", re.IGNORECASE)
_FOOTER_STRONG_LINE_RE = re.compile(
    r"^(?:if you (?:liked|enjoyed) this (?:one|post|article|piece|perspective|talk|essay)\b"
    r"|if you found this post (?:informative|helpful|useful)\b|reply via\b|for comments,? please send"
    r"|discuss on bluesky|fork on tangled|the (?:post|article) .{1,300} (?:appeared first on|first appeared on)"
    r"|this article was adapted from|click on \"view comments\"|thank you for visiting my blog)", re.IGNORECASE)
_FOOTER_WEAK_RE = re.compile(
    r"^(?:(?:related|comments?|like this:|about the author|stay in the loop)\s*[:：]?"
    r"|copyright\s*©.*|©\s*(?:\d{4}|20).*)$", re.IGNORECASE)
_FOOTER_HEADING_MAX = 80
_FOOTER_LINE_MAX = 400
_FOOTER_FROM = 0.4        # 强标记至少在这个位置之后（按段数）
_FOOTER_SHARE_MAX = 0.65  # 切掉的字不超过全篇的这么多（评论多的博客，评论区能比正文还长）
_FOOTER_ITEM_MAX = 1500   # 要切的那一截里有比这长的一段：多半是正文，不切
_FOOTER_WEAK_LAST = 6     # 弱标记只在最后这么多段里认（也要在后 40% 里）
_FOOTER_WEAK_ITEM_MAX = 160   # 弱标记后面每段都不超过这么长（页脚里都是短行）
_JUNK_RE = re.compile(
    r"^(?:your browser does not support the video tag\.?|subscribe now|subscribe|pay what you like|share"
    r"|<\?xml\b.*|<svg\b.*|<!doctype svg\b.*)$", re.IGNORECASE | re.DOTALL)
_FOOTNOTE_RE = re.compile(r"^\[\^?\d{1,3}\]:?\s+\S")
_TAIL_JUNK_RE = re.compile(
    r"^(?:-{3,}|_{3,}|read more|\(?continue reading.{0,60}\)?|read on website.{0,120})$", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d{1,3}[.)])\s")
_CJK_RE = re.compile(r"[㐀-鿿豈-﫿぀-ヿ가-힯]")


def _plain_line(text) -> str:
    """一段的纯文字：去掉行首的 # 和整行加粗。"""
    t = str(text).strip()
    t = re.sub(r"^#{1,6}\s+", "", t)
    return t.strip("*").strip()


def _words(t: str) -> int:
    """词数：中日韩文字一个字算一个词（中文句子里没有空格）。"""
    return len(_CJK_RE.sub(" ", t).split()) + len(_CJK_RE.findall(t))


def _is_meta_line(text) -> bool:
    raw = str(text).strip()
    t = _plain_line(raw)
    if not t or _LIST_ITEM_RE.match(raw) or len(t) > _META_MAX or t[-1] in ".!?。！？":
        return False
    if _META_LINE_RE.match(t):
        return True
    m = _DATE_RE.search(t)
    if not m:
        return False
    rest = (t[:m.start()] + " " + t[m.end():]).strip()
    rest = _DATE_RE.sub(" ", rest).strip()   # 「December 3, 2026December 3, 2026」那样写两遍的
    return _META_REST_RE.match(rest) is not None or _words(rest) <= _META_REST_WORDS


def _is_name_line(text) -> bool:
    """站名、作者名那样的一行：很短、没有句号、没有日期，不是列表项。"""
    raw = str(text).strip()
    t = _plain_line(raw)
    return (0 < len(t) <= 40 and _words(t) <= 6 and t[-1] not in ".!?。！？:：" and not _DATE_RE.search(t)
            and not _LIST_ITEM_RE.match(raw))


def _is_strong_mark(text) -> bool:
    t = _plain_line(text)
    return bool((len(t) <= _FOOTER_HEADING_MAX and _FOOTER_STRONG_HEADING_RE.match(t))
                or (len(t) <= _FOOTER_LINE_MAX and _FOOTER_STRONG_LINE_RE.match(t)))


def _is_heading_like(text) -> bool:
    """像小标题：「## …」或整段只有一处加粗（「**Formatting**」）。「**Blog** ⚡ **Home page**」这种页脚链接不算。"""
    raw = str(text).strip()
    return bool(re.match(r"^#{1,6}\s", raw) or re.fullmatch(r"\*\*[^*]{1,80}\*\*", raw))


def _footer_start(out: list) -> Optional[int]:
    """页脚从哪一段起：强标记、弱标记各找第一个合格的，取靠前的那个。没有返回 None。"""
    total = sum(len(str(p[1])) for p in out)
    lo = max(1, int(len(out) * _FOOTER_FROM))
    strong = None
    for i in range(lo, len(out)):
        if not _is_strong_mark(out[i][1]):
            continue
        tail = out[i:]
        if sum(len(str(p[1])) for p in tail) > total * _FOOTER_SHARE_MAX:
            continue
        if any(len(str(p[1])) > _FOOTER_ITEM_MAX for p in tail):
            continue
        # 前面紧挨着的强标记（更早那个算下来切得太多才轮到这里）：一起去掉，不留半截
        while i - 1 >= lo and _is_strong_mark(out[i - 1][1]):
            i -= 1
        strong = i
        break
    weak = None
    for i in range(max(1, len(out) - _FOOTER_WEAK_LAST, int(len(out) * (1 - _FOOTER_FROM))), len(out)):
        t = _plain_line(out[i][1])
        if len(t) > _FOOTER_HEADING_MAX or not _FOOTER_WEAK_RE.match(t):
            continue
        tail = out[i + 1:]
        if any(len(str(p[1]).strip()) > (_FOOTER_ITEM_MAX if _LIST_ITEM_RE.match(str(p[1]).strip())
                                           else _FOOTER_WEAK_ITEM_MAX) for p in tail):
            continue   # 后面有正文那么长的段：标记是正文里的一句（链接列表可以长）
        if any(_is_heading_like(p[1]) and not _FOOTER_WEAK_RE.match(_plain_line(p[1])) for p in tail):
            continue   # 后面还有别的小标题：是正文里的一节，不是页脚
        weak = i
        break
    found = [i for i in (strong, weak) if i is not None]
    return min(found) if found else None


def _trim_blog_chrome(paragraphs: list, title: str) -> list:
    """博客页面上的杂项，规则见上。去完一段都不剩就原样返回。"""
    out = list(paragraphs)
    # 开头：日期行（连同它前面紧挨着的站名、作者名）、署名行；去完再看一次重复的标题
    # 只看从第一段起连着的那几段：中间夹了正文就停（正文里按日期分节的时间线小标题不动）
    last = -1
    for i in range(min(_META_SCAN, len(out) - 1)):
        if _is_meta_line(out[i][1]):
            last = i
        elif not _is_name_line(out[i][1]):
            break
    if last >= 0:
        out = out[last + 1:]
        if len(out) > 1 and _same_title(str(out[0][1]), title):
            out = out[1:]
    # 末尾：页脚标记起到结尾；夹在里面的脚注（「[1] …」「[^1]: …」）留着
    cut = _footer_start(out)
    if cut:
        out = out[:cut] + [p for p in out[cut:] if _FOOTNOTE_RE.match(_plain_line(p[1]))]
    # 任何位置：零散的按钮、占位提示
    out = [p for p in out if not _JUNK_RE.match(_plain_line(p[1]))] or out
    # 结尾多出来的分隔线、「Read more」、只有一个日期的一行（页脚前面那行发表日期）
    while len(out) > 1 and (_TAIL_JUNK_RE.match(_plain_line(out[-1][1])) or _DATE_ONLY_RE.match(_plain_line(out[-1][1]))):
        out = out[:-1]
    return out or list(paragraphs)


# 有的订阅源每篇只给一段节选，长度够得上「有正文」，其实全文在文章页上。WordPress 的节选源最常见：
# 末尾固定跟一句「The post/article 〈标题〉 appeared first on 〈站名〉.」（THE DECODER），或者以「[…]」「Read more」收尾。
_FEED_EXCERPT_TAIL_RE = re.compile(
    r"^the (post|article|story|entry) .+ (appeared first on|first appeared on) .+$"
    r"|(\[(…|\.\.\.)\]|…|\.\.\.)\s*$"
    r"|^\s*[\(\[]{0,2}(read more|continue reading|read the full (article|story|post))\b.{0,80}$",
    re.IGNORECASE | re.DOTALL)
_FEED_EXCERPT_MAX = 3000    # 比这长的不当节选：全文源里结尾带省略号的文章不少
_FULL_TEXT_MIN_RATIO = 1.5  # 文章页抠出来的正文至少比节选长这么多倍才换


def _is_feed_excerpt(paragraphs, html: str = "") -> bool:
    texts = [str(p[1]).strip() for p in paragraphs if len(p) > 1 and str(p[1]).strip()]
    if not texts or sum(len(t) for t in texts) > _FEED_EXCERPT_MAX:
        return False
    if _FEED_EXCERPT_TAIL_RE.search(texts[-1]):
        return True
    if html:
        # 有的站（如 The Guardian）把「Continue reading...」放在裸 <a> 里、没有 <p> 包裹，
        # _html_to_paragraphs 不会收它；检查 HTML 末尾最后一个可见文本。
        soup = BeautifulSoup(html, "lxml")
        for junk in soup.find_all(["script", "style", "noscript", "template"]):
            junk.decompose()
        for tail in reversed(list(soup.stripped_strings)):
            if tail:
                return bool(_FEED_EXCERPT_TAIL_RE.search(tail))
    return False


def _rss_excerpt_result(entry: dict, paragraphs: list) -> bool:
    """识别仍是 RSS 节选的结果；失败时留下的短缓存必须允许重试全文。"""
    if _is_feed_excerpt(paragraphs):
        return True
    html = entry.get("rss_content_html") or ""
    excerpt = _html_to_paragraphs(html)
    if not (entry.get("rss_summary_only") or _is_feed_excerpt(excerpt, html)):
        return False
    if sum(len(t) for _, t in paragraphs) >= sum(len(t) for _, t in excerpt) * _FULL_TEXT_MIN_RATIO:
        return False
    # 长度不足不等于节选：已有全文可能经过翻译或来自旧版本，只有文字仍来自 RSS 才重试。
    feed_text = " ".join(t for _, t in excerpt)
    return all(t.strip() in feed_text for _, t in paragraphs)


def _full_text_for_excerpt(url: str, excerpt: list) -> list:
    """订阅源只给了节选：去文章页取全文。取不到（被拦截、页面不在、抠不出更长的正文）就用节选，
    去掉末尾那句「appeared first on」。"""
    full = None
    if url:
        try:
            full = _fetch_generic_article_paragraphs(url)
        except (FetchBlocked, PageGone):
            full = None
    size = sum(len(t) for _, t in excerpt)
    if full and sum(len(t) for _, t in full) >= size * _FULL_TEXT_MIN_RATIO:
        return full
    kept = [p for p in excerpt if not re.search(r"(appeared first on|first appeared on)", p[1], re.IGNORECASE)]
    return kept or excerpt


# --------------------------------------------------------------------------
# 文章页下载：被网站拦截时重试一次；页面上没有正文时，跟 meta refresh 跳转或「Read the paper」链接去拿正文。
# fetch_generic_article_entry 和 _fetch_generic_article_paragraphs 共用。
# --------------------------------------------------------------------------

class PageGone(RuntimeError):
    """订阅源里列着、文章页却不存在（HTTP 404、410）。跟「页面在、但抠不出正文」分开报。"""

    def __init__(self, code: int):
        super().__init__(f"原文链接打不开（HTTP {code}），网站上没有这一页")
        self.code = code


class FetchBlocked(RuntimeError):
    """网站拦截了自动抓取（403/429/503，或者回了一张人机验证页）。过一会儿再试常常就好。"""


BLOCKED_STATUS = (403, 429, 503)
BLOCKED_RETRY_DELAY = 5   # 秒：第一次被拦截后等这么久再试一次
META_REFRESH_MAX_HOPS = 2
# 人机验证页的认法：看得见的字很少，又带下面这些字样。宁可漏认，不要把真文章认成验证页。
_CHALLENGE_MAX_TEXT = 1000
_CHALLENGE_MARKERS = ("just a moment", "enable js", "enable javascript and cookies", "attention required", "captcha")
_PAPER_LINK_TEXTS = {"read the paper", "read the full paper", "read paper", "阅读论文", "查看论文"}


def _looks_like_challenge(url: str, raw: bytes) -> bool:
    if len(raw) > 200_000 or _looks_like_pdf(url, raw):
        return False
    soup = _html_soup(raw)
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    if len(text) > _CHALLENGE_MAX_TEXT or not any(m in text.lower() for m in _CHALLENGE_MARKERS):
        return False
    # 带着跳转去别的地址的是中转页（「Just a moment, redirecting…」），不是验证页：让调用方跟着跳转走。
    # 验证页的 meta refresh 没有地址、或者只是刷新自己
    target = _meta_refresh_target(soup, url)
    if target and target.split("#", 1)[0] != url.split("#", 1)[0]:
        return False
    article = _select_article_container(soup)   # 抠得出正文的不算，哪怕提到了 captcha
    return article is None or not _substantial_paragraphs(str(article))


def _get_page(url: str) -> tuple[bytes, str]:
    """下载一个文章页，返回 (字节, 经 HTTP 跳转后的链接)。被拦截就等 BLOCKED_RETRY_DELAY 秒再试一次，
    还被拦截抛 FetchBlocked；别的网络失败照旧抛 URLError。"""
    for attempt in range(2):
        _last_final_url.set(None)
        try:
            raw = _http_get(url)
        except urllib.error.HTTPError as e:
            if e.code not in BLOCKED_STATUS:
                raise
            why = f"HTTP {e.code}"
        else:
            final = _last_final_url.get() or url
            if not _looks_like_challenge(final, raw):
                return raw, final
            why = "回了人机验证页"
        if attempt == 0:
            time.sleep(BLOCKED_RETRY_DELAY)
    raise FetchBlocked(f"网站拦截了自动抓取（{why}），过一会儿可以再试")


def _web_link(base: str, href: str) -> Optional[str]:
    try:
        link = urllib.parse.urljoin(base, href.strip())
    except ValueError:
        return None
    return link if urllib.parse.urlparse(link).scheme in ("http", "https") else None


def _meta_refresh_target(soup: BeautifulSoup, base: str) -> Optional[str]:
    for tag in soup.find_all("meta", attrs={"http-equiv": True, "content": True}):
        if tag["http-equiv"].strip().lower() != "refresh":
            continue
        m = re.search(r"url\s*=\s*['\"]?([^'\"\s]+)", tag["content"], re.IGNORECASE)
        if m:
            return _web_link(base, m.group(1))
    return None


def _paper_link_target(soup: BeautifulSoup, base: str) -> Optional[str]:
    """页面上文字是「Read the paper」一类的链接。不止一个不同的链接时不猜，返回 None。"""
    links = set()
    for a in soup.find_all("a", href=True):
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip(" →›»>↗.:：").lower()
        if text in _PAPER_LINK_TEXTS:
            link = _web_link(base, a["href"])
            if link:
                links.add(link.split("#", 1)[0])
    return links.pop() if len(links) == 1 else None


def _fetch_article_pages(url: str) -> tuple[bytes, Optional[str], bytes]:
    """下载文章页，返回 (标题、日期、分类取自的页面, 正文所在页的链接, 正文所在页)。
    页面上没有正文时：先跟 meta refresh（一共最多 META_REFRESH_MAX_HOPS 次），再跟唯一的「Read the paper」链接（一次）。
    正文就在原页面、或者哪里都没找到正文时，链接是 None，正文所在页就是最后下载的那页，由调用方照旧判断。
    跟过 meta refresh 的页面就是文章本身，标题等也从它取；跟论文链接的，标题等还从封面页取。"""
    raw, cur_url = _get_page(url)
    meta_raw, body_url = raw, None
    visited = {url, cur_url}
    hops, paper_followed = 0, False
    while not _looks_like_pdf(cur_url, raw):
        soup = _html_soup(raw)
        article = _select_article_container(soup)
        if article is not None and _substantial_paragraphs(str(article)):
            break
        target = _meta_refresh_target(soup, cur_url) if hops < META_REFRESH_MAX_HOPS else None
        if target and target not in visited:
            hops += 1
        else:
            target = None if paper_followed else _paper_link_target(soup, cur_url)
            if not target or target in visited:
                return meta_raw, None, raw
            paper_followed = True
        visited.add(target)
        raw, cur_url = _get_page(target)
        visited.add(cur_url)
        body_url = cur_url
        if not paper_followed:
            meta_raw = raw
    return meta_raw, body_url, raw


def _fetch_generic_article_paragraphs(url: str) -> Optional[list[tuple[float, str]]]:
    """RSS 里只有摘要时抓文章页正文。被网站拦截抛 FetchBlocked，文章页不存在抛 PageGone，别的抓不到返回 None。"""
    body = _fetch_generic_article_body(url)
    return body["paragraphs"] if body else None


def _fetch_generic_article_body(url: str, *, raise_network: bool = False) -> Optional[dict]:
    """同 _fetch_generic_article_paragraphs，多带上正文本身：网页是 {"paragraphs", "html": 挑出的正文容器, "base": 正文所在页},
    PDF 是 {"paragraphs", "text"}。fetch_source_article 拿 html 转成带图片、链接的 Markdown。
    raise_network=True：别的 HTTP 错误、网络错误（URLError）原样抛出，不当成「页面上没有正文」返回 None。"""
    try:
        _meta_raw, body_url, raw = _fetch_article_pages(url)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise PageGone(e.code) from e
        if raise_network:
            raise
        return None
    except urllib.error.URLError:
        if raise_network:
            raise
        return None
    url = body_url or url
    if _looks_like_pdf(url, raw):
        try:
            text = _extract_pdf_text(raw)
        except RuntimeError:
            return None
        paragraphs = [(0.0, re.sub(r"\s+", " ", p).strip())
                      for p in re.split(r"\n\s*\n", text) if p.strip()]
        return {"paragraphs": paragraphs, "text": text} if paragraphs else None
    soup = _html_soup(raw)
    article = _select_article_container(soup)
    if article is None:
        return None
    html = str(article)
    paragraphs = _substantial_paragraphs(html)
    return {"paragraphs": paragraphs, "html": html, "base": url} if paragraphs else None


# --------------------------------------------------------------------------
# 链接直接指向一份 PDF（而不是网页）：不少论文/报告/白皮书就是裸的 .pdf 链接，
# 跟网页文章共用同一个入口（fetch_generic_article_entry），只是正文抽取方式
# 换成 pypdf，不走 HTML 解析。
# --------------------------------------------------------------------------


def _looks_like_pdf(url: str, data: bytes) -> bool:
    if url.split("?", 1)[0].lower().endswith(".pdf"):
        return True
    return data[:5] == b"%PDF-"


# PDF 的上限和「扫描版」的认法：论文（core/papers.py）和手机（apps/mobile-ios/Shared/Paper.swift）用同一套常量
PDF_MAX_BYTES = 50 * 1024 * 1024
PDF_MAX_PAGES = 1000
PDF_SCANNED_CHARS_PER_PAGE = 20   # 平均每页不到这么多个非空白字：算扫描版（没有文字层）
PDF_SCANNED_MESSAGE = "这份 PDF 是扫描版，取不出文字"
PDF_TOO_BIG_MESSAGE = "PDF 超过 50MB，不处理"
PDF_TOO_LONG_MESSAGE = "PDF 超过 1000 页，不处理"


def pdf_scanned(pages: list[str]) -> bool:
    """全文几乎没有文字：非空白字平均每页不到 PDF_SCANNED_CHARS_PER_PAGE 个（同手机 Paper.scanned）。"""
    chars = sum(1 for p in pages for ch in p if not ch.isspace())
    return chars < PDF_SCANNED_CHARS_PER_PAGE * max(len(pages), 1)


def pdf_pages(data: bytes) -> list[str]:
    """PDF 每页的文字。超过 50MB、1000 页，或者是扫描版，抛 RuntimeError（文案见上面几个常量）。"""
    if len(data) > PDF_MAX_BYTES:
        raise RuntimeError(PDF_TOO_BIG_MESSAGE)
    try:
        import pypdf
    except ImportError as e:
        raise RuntimeError("未安装 pypdf（pip install pypdf），无法解析 PDF") from e
    import io
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if len(reader.pages) > PDF_MAX_PAGES:
            raise RuntimeError(PDF_TOO_LONG_MESSAGE)
        pages = [(p.extract_text() or "").strip() for p in reader.pages]
    except RuntimeError:
        raise
    except Exception as e:  # pypdf 对损坏/加密 PDF 的异常类型不固定，统一包装
        raise RuntimeError(f"PDF 解析失败：{e}") from e
    if pdf_scanned(pages):
        # 常见于扫描版 PDF（整页是图片，没有可提取的文字层）；不是代码的错，
        # 但必须明确说出来，不能悄悄生成一篇空笔记/空文字记录。
        raise RuntimeError(PDF_SCANNED_MESSAGE)
    return pages


def _extract_pdf_text(data: bytes) -> str:
    return "\n\n".join(p for p in pdf_pages(data) if p)


def _guess_pdf_title(data: bytes, url: str) -> str:
    try:
        import pypdf
        import io
        meta = pypdf.PdfReader(io.BytesIO(data)).metadata
        if meta and meta.title and meta.title.strip():
            return meta.title.strip()
    except Exception:  # noqa: BLE001
        pass
    # 退到用链接里的文件名——只有链接本身真的以 .pdf 结尾时才去掉这个后缀；
    # 像 arxiv.org/pdf/1706.03762 这种论文 id 里本身带点号，用 os.path.splitext
    # 会把 "1706.03762" 错切成 "1706"，看着像被截断了。
    name = os.path.basename(urllib.parse.urlparse(url).path)
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    name = name.replace("_", " ").replace("-", " ").strip()
    return name or url


# --------------------------------------------------------------------------
# 任意单篇网页文章：给"从剪贴板批量提取链接"这类场景用——链接本身既不是
# YouTube/Substack/公众号，也不属于哪个订阅源，就是一篇普通网页文章，
# 尽量抠出标题、正文、发布时间，当一条独立的议题处理。
# --------------------------------------------------------------------------

_ARTICLE_DATE_META_NAMES = (
    "article:published_time", "og:article:published_time",
    "article:modified_time", "date", "pubdate", "publishdate",
)


def _guess_article_published(soup: BeautifulSoup):
    """网页文章的发表时间：带时差的 ISO（article:published_time 一般都带）是时刻，不带的只取那天。同手机 Clipper.metadata。"""
    raws = []
    for name in _ARTICLE_DATE_META_NAMES:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            raws.append(tag["content"].strip())
    time_tag = soup.find("time", attrs={"datetime": True})
    if time_tag:
        raws.append(time_tag["datetime"].strip())
    for raw in raws:
        if not re.match(r"\d{4}-\d{2}-\d{2}", raw):
            continue
        when = doctime.parse(raw)
        if when is None:
            try:
                when = date.fromisoformat(raw[:10])
            except ValueError:
                continue
        return when
    return None


def _guess_article_publish_date(soup: BeautifulSoup) -> Optional[str]:
    when = _guess_article_published(soup)
    return doctime.day(when).strftime("%Y%m%d") if when else None


def fetch_generic_article_entry(url: str) -> dict:
    """把任意一个网页文章链接解析成一条议题（不是一份列表）。抠不出正文/链接
    打不开就抛 RuntimeError，调用方据此把这条链接标记为"跳过"；被网站拦截抛它的子类 FetchBlocked。"""
    try:
        raw, body_url, body_raw = _fetch_article_pages(url)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise RuntimeError(f"打不开这个链接（{e}）") from e
    if body_url:
        return article_entry_from_raw(url, raw, body_url, body_raw)
    return article_entry_from_raw(url, raw)


def article_entry_from_raw(url: str, raw: bytes, body_url: Optional[str] = None,
                           body_raw: Optional[bytes] = None) -> dict:
    """fetch_generic_article_entry 下载以后的那一半：已经拿到的页面字节解析成一条议题（论文抓 arXiv 网页版时直接用）。
    body_url、body_raw：正文在另一页（跟了 meta refresh 或「Read the paper」链接）时那一页的链接和字节；
    标题、日期、分类照旧从 raw 取，条目里记下 body_url。这里不再联网。"""
    if _looks_like_pdf(url, raw):
        text = _extract_pdf_text(raw)
        entry = {
            "index": 1,
            "id": _stable_id(url),
            "title": _guess_pdf_title(raw, url),
            "duration": 0,
            "url": url,
            "source_type": "article",
            "is_raw_session": False,
            "article_text": text,
        }
        return entry

    # is_rss_url() 只是个基于 URL 形态的启发式，逮不住 feeds.xxx.com/xxx 这类看不出
    # 后缀的订阅源地址——这类链接如果漏网走到这里，用 HTML 解析器硬啃一遍 XML，
    # 会把整个 feed 当成"一大段正文"存下来，标题也会变成 feed 本身的频道名。
    # 这里直接嗅探内容开头，是 XML/RSS/Atom 就报错，让调用方按"跳过"处理。
    if re.match(rb"\s*(?:\xef\xbb\xbf)?\s*(<\?xml|<rss\b|<feed\b)", raw[:512], re.IGNORECASE):
        raise RuntimeError("这个链接返回的是 RSS/Atom 订阅源内容，不是单篇文章")
    soup = _html_soup(raw)
    # 链到列表页的分类：整页找（团队链接常常不在正文容器里），要在挑正文容器之前——那一步会摘掉推荐区块
    categories = page_categories(url, soup)

    body: dict
    if body_url and body_raw is not None and _looks_like_pdf(body_url, body_raw):
        body = {"article_text": _extract_pdf_text(body_raw)}
    else:
        separate = body_url and body_raw is not None and body_raw is not raw   # 跟 meta refresh 到的页：就是 raw 本身
        article = _select_article_container(_html_soup(body_raw) if separate else soup)
        if article is None or not _substantial_paragraphs(str(article)):
            raise RuntimeError("没能在页面里抠出足够的正文内容")
        body = {"article_content_html": str(article)}

    title_node = soup.select_one("h1") or soup.title
    title = title_node.get_text(strip=True) if title_node else url

    entry = {
        "index": 1,
        "id": _stable_id(url),
        "title": title or "Untitled",
        "duration": 0,
        "url": url,
        "source_type": "article",
        "is_raw_session": False,
        **body,
    }
    if body_url:
        entry["body_url"] = body_url
    doctime.stamp_entry(entry, _guess_article_published(soup))
    if categories:
        entry["categories"] = categories
    return entry


# --------------------------------------------------------------------------
# 没有 RSS 的网站（比如资讯列表页）：绝大多数现代网站不管是不是博客，都会为
# 搜索引擎生成一份 sitemap.xml——跟 RSS 是两回事（没有摘要，不一定带更新
# 时间），但列出了"这个站点有哪些页面"，拿它模拟"这个源现在有什么"，配合
# 已有的"新增 id 跟 manifest 比对"那套逻辑，就能像跟 RSS 一样跟踪一个没有
# RSS 的网站。只在 fetch_playlist() 试过 Substack、RSS 都失败之后才会走到
# 这里（见 pipeline.fetch_playlist），不用担心"其实有 RSS 只是没试对"。
# --------------------------------------------------------------------------

# 取最近这些 + 每条都要请求正文，两头都要控制成本——sitemap 常常有几百上千个
# 页面，不加这个上限，添加一个订阅就要发几百个请求。
SITEMAP_MAX_ENTRIES = 20

# 列表页：有的网站把「某个团队/栏目的文章列表」也放进 sitemap，路径跟文章在同一个前缀下，
# 又常常更新，会挤占最新 20 条的名额，处理时还抠不出正文。这里按网站登记哪些路径是列表页：
# 列表页不当文章；它链接的文章归到它名下，分类名取正则第一组（连字符换空格、每个词首字母大写）。
# 别的网站有同样情况，加一行。网站按去掉 www. 的主机名记。
LIST_PAGE_RULES: dict[str, list[re.Pattern]] = {
    "anthropic.com": [re.compile(r"^/research/team/([^/]+)/?$")],
}


def list_page_label(url: str) -> str:
    """url 是登记过的列表页时返回分类名（如 Frontier Red Team），不是返回空串。"""
    parsed = urllib.parse.urlparse(url)
    for rule in LIST_PAGE_RULES.get((parsed.hostname or "").removeprefix("www."), []):
        m = rule.match(parsed.path)
        if m:
            return m.group(1).replace("-", " ").title()
    return ""


def merge_categories(first, second) -> list[str]:
    """两份分类合在一起：先 first 后 second，保持先后、不重复。不是列表的当没有，不是字符串的项丢掉。"""
    out: list[str] = []
    for c in (first if isinstance(first, list) else []) + (second if isinstance(second, list) else []):
        if isinstance(c, str) and c and c not in out:
            out.append(c)
    return out


def page_categories(page_url: str, soup: BeautifulSoup) -> list[str]:
    """文章页里链到列表页的那几个分类名，按页面里出现的先后、不重复。网站没登记列表页时返回空列表。"""
    if (urllib.parse.urlparse(page_url).hostname or "").removeprefix("www.") not in LIST_PAGE_RULES:
        return []
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        try:
            label = list_page_label(urllib.parse.urljoin(page_url, a["href"]))
        except ValueError:   # 写坏的链接（如 http://[bad/x）：跳过这一个，不能让整篇处理失败
            continue
        if label and label not in out:
            out.append(label)
    return out


def _discover_sitemap_url(seed_url: str, prefetched: Optional[dict] = None) -> Optional[str]:
    """从 robots.txt 里找 Sitemap: 声明（标准做法，比瞎猜路径准），找不到再退
    回几个最常见的固定路径。试固定路径时已经把整份 sitemap 下载下来了，传了
    prefetched 就顺手存进去，后面解析时不用再下载一遍。"""
    parsed = urllib.parse.urlparse(seed_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    try:
        robots = _http_get(f"{origin}/robots.txt", timeout=10).decode("utf-8", errors="replace")
        m = re.search(r"(?im)^Sitemap:\s*(\S+)", robots)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    for path in ("/sitemap.xml", "/sitemap_index.xml"):
        candidate = origin + path
        try:
            data = _http_get(candidate, timeout=10)
            if prefetched is not None:
                prefetched[candidate] = data
            return candidate
        except Exception:
            continue
    return None


def _parse_sitemap_xml(data: bytes) -> tuple[list[str], list[tuple[str, Optional[str]]]]:
    """解析一份 sitemap XML：<sitemapindex> 返回子 sitemap 的链接列表，<urlset>
    返回 (url, lastmod) 列表——两种情况互斥，用不上的那个返回空列表。"""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return [], []
    ns = {"sm": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
    tag = root.tag.rsplit("}", 1)[-1]

    def _find(elem, name):
        return elem.find(f"sm:{name}", ns) if ns else elem.find(name)

    if tag == "sitemapindex":
        children = []
        for sm in (root.findall("sm:sitemap", ns) if ns else root.findall("sitemap")):
            loc = _find(sm, "loc")
            if loc is not None and loc.text:
                children.append(loc.text.strip())
        return children, []

    urls = []
    for u in (root.findall("sm:url", ns) if ns else root.findall("url")):
        loc = _find(u, "loc")
        if loc is None or not loc.text:
            continue
        lastmod_el = _find(u, "lastmod")
        lastmod = lastmod_el.text.strip() if lastmod_el is not None and lastmod_el.text else None
        urls.append((loc.text.strip(), lastmod))
    return [], urls


def _collect_sitemap_urls(sitemap_url: str, path_prefix: str, allow_children: bool = True,
                          prefetched: Optional[dict] = None) -> list[tuple[str, Optional[str]]]:
    """把一份（可能是索引式的）sitemap 拉平成 (url, lastmod) 列表，只保留路径
    以 path_prefix 开头的页面。子 sitemap 只递归这一层——大部分站点最多两层，
    再深一层容易演变成没有边界地抓遍整个站点的一堆 sitemap 文件。"""
    data = (prefetched or {}).get(sitemap_url)
    if data is None:
        try:
            data = _http_get(sitemap_url, timeout=20)
        except Exception:
            return []
    children, urls = _parse_sitemap_xml(data)
    if children:
        if not allow_children:
            return []
        # 子 sitemap 的文件名/路径经常带类别提示（sitemap-news.xml 之类），
        # 名字里含 path_prefix 关键字的优先抓，减少浪费在不相关子 sitemap 上的请求。
        hint = path_prefix.strip("/").split("/")[0] if path_prefix.strip("/") else ""
        if hint:
            children = sorted(children, key=lambda c: hint.lower() not in c.lower())
        merged: list[tuple[str, Optional[str]]] = []
        for child in children[:8]:
            merged.extend(_collect_sitemap_urls(child, path_prefix, allow_children=False))
        return merged
    return [(u, lastmod) for u, lastmod in urls if urllib.parse.urlparse(u).path.startswith(path_prefix)]


def _sitemap_lastmod_ts(lastmod: str) -> Optional[float]:
    try:
        s = lastmod.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _sitemap_lastmod_to_date(lastmod: str) -> Optional[str]:
    # 按网站自己写的日期取，不做时区换算：只写了日期的 "2026-09-18" 会被当成本地
    # 零点，换算到 UTC 后在东半球就变成前一天了。
    try:
        s = lastmod.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).strftime("%Y%m%d")
    except Exception:
        return None


def _title_from_url(page_url: str) -> str:
    slug = urllib.parse.unquote(urllib.parse.urlparse(page_url).path.rstrip("/").rsplit("/", 1)[-1])
    slug = re.sub(r"\.(html?|php|aspx?)$", "", slug, flags=re.IGNORECASE)
    words = re.sub(r"[-_]+", " ", slug).strip()
    return (words[:1].upper() + words[1:]) if words else page_url


def _list_page_articles(list_pages: list[str], candidates: list[tuple[str, Optional[str]]],
                        path_prefix: str) -> dict[str, list[str]]:
    """逐个抓列表页（每页一个请求，打不开的跳过），收集上面链到的、同一路径前缀下的文章：
    {文章链接: [分类名…]}，按列表页、页内先后排。文章链接尽量用 sitemap 里的原样写法（先比路径原样，
    再不分大小写），这样 id 跟以前处理记录里的一致；sitemap 里没有的用页面链接拼出来的绝对地址。"""
    exact = {urllib.parse.urlparse(u).path: u for u, _ in candidates}
    folded = {}
    for u, _ in candidates:
        folded.setdefault(urllib.parse.urlparse(u).path.rstrip("/").casefold(), u)
    out: dict[str, list[str]] = {}
    for page in list_pages:
        label = list_page_label(page)
        try:
            soup = _html_soup(_http_get(page))
        except Exception:  # noqa: BLE001  一个列表页打不开不影响检查
            continue
        host = (urllib.parse.urlparse(page).hostname or "").removeprefix("www.")
        for a in soup.find_all("a", href=True):
            try:
                link = urllib.parse.urlparse(urllib.parse.urljoin(page, a["href"]))
                link.hostname   # 写坏的链接有的到这里才报错
            except ValueError:   # 一个写坏的链接不能让整条订阅的检查失败
                continue
            if link.scheme not in ("http", "https") or (link.hostname or "").removeprefix("www.") != host:
                continue
            if not link.path.startswith(path_prefix) or link.path == path_prefix:
                continue
            article = (exact.get(link.path) or folded.get(link.path.rstrip("/").casefold())
                       or f"{link.scheme}://{link.netloc}{link.path}")
            if list_page_label(article):
                continue
            labels = out.setdefault(article, [])
            if label not in labels:
                labels.append(label)
    return out


def fetch_sitemap_playlist(url: str, fetch_bodies: bool = True) -> dict:
    """把一个没有 RSS 的网页链接（比如资讯列表页）通过它的 sitemap.xml 模拟成
    一份"订阅源"。只保留 URL 路径以种子链接路径为前缀的页面——不然会把"关于
    我们""招聘""法务条款"这些跟种子链接毫不相关的页面也当成"内容"混进来。

    sitemap 只有 URL（可能有更新时间），没有标题和正文：
    - fetch_bodies=True：逐个抓候选页面的正文（复用 fetch_generic_article_entry），
      单条打不开就跳过——临时链接这种"马上就要处理"的场景用；
    - fetch_bodies=False：只列链接，标题从链接推断，正文等真正处理时再抓
      （见 fetch_source_text）——订阅的"检查新内容"用，一次检查只需要一两个请求。

    登记过的列表页（LIST_PAGE_RULES）两种情况都不当文章。fetch_bodies=False 时还逐个抓列表页
    （每页多一个请求），把上面链到的文章也列出来（不受 20 条上限限制），带上 categories（分类名列表）。
    """
    url = url if "://" in url else f"https://{url}"   # 下面找 robots.txt 也要用补全后的
    parsed = urllib.parse.urlparse(url)
    seed_path = parsed.path.rstrip("/")
    path_prefix = f"{seed_path}/" if seed_path else "/"

    prefetched: dict = {}
    sitemap_url = _discover_sitemap_url(url, prefetched)
    if not sitemap_url:
        raise RuntimeError("这个网站没有找到 sitemap.xml，也没有 RSS/Atom 订阅源，暂不支持跟踪")

    seen: set[str] = set()
    candidates: list[tuple[str, Optional[str]]] = []
    list_pages: list[str] = []   # 登记过的列表页（LIST_PAGE_RULES）：不当文章
    for page_url, lastmod in _collect_sitemap_urls(sitemap_url, path_prefix, prefetched=prefetched):
        if page_url in seen:
            continue
        seen.add(page_url)
        if list_page_label(page_url):
            list_pages.append(page_url)
        else:
            candidates.append((page_url, lastmod))
    if not candidates:
        raise RuntimeError(f"在这个网站的 sitemap 里没有找到 {path_prefix} 开头的页面")

    def _sort_key(item):
        _u, lastmod = item
        ts = _sitemap_lastmod_ts(lastmod) if lastmod else None
        return (0, -ts) if ts is not None else (1, 0.0)

    candidates.sort(key=_sort_key)
    linked: dict[str, list[str]] = {}   # 列表页链到的文章 → 分类名
    if not fetch_bodies:
        linked = _list_page_articles(sorted(list_pages), candidates, path_prefix)
    top = candidates[:SITEMAP_MAX_ENTRIES]
    # 列表页链到、但不在最新 20 条里的文章也列出来（只列链接，不多发请求）
    in_top = {u for u, _ in top}
    lastmods = dict(candidates)
    top += sorted(((u, lastmods.get(u)) for u in linked if u not in in_top), key=_sort_key)

    entries = []
    skipped = []
    for idx, (page_url, lastmod) in enumerate(top, start=1):
        if not fetch_bodies:
            entry = {
                "index": idx, "id": _stable_id(page_url), "title": _title_from_url(page_url),
                "duration": 0, "url": page_url, "source_type": "article", "is_raw_session": False,
            }
            date_str = _sitemap_lastmod_to_date(lastmod) if lastmod else None
            if date_str:
                entry["publish_date"] = date_str
            if linked.get(page_url):
                entry["categories"] = linked[page_url]
            entries.append(entry)
            continue
        try:
            entry = fetch_generic_article_entry(page_url)
        except Exception as e:
            skipped.append({"url": page_url, "reason": str(e)})
            continue
        entry["index"] = idx
        if lastmod and not entry.get("publish_date"):
            date_str = _sitemap_lastmod_to_date(lastmod)
            if date_str:
                entry["publish_date"] = date_str
        entries.append(entry)
    if not entries:
        raise RuntimeError("sitemap 里找到了页面，但都抓不到正文（可能是列表页而非文章页占了大多数）")

    domain = parsed.netloc.removeprefix("www.")
    path_label = seed_path.strip("/").split("/")[-1].replace("-", " ").title() if seed_path else ""
    summit_title = f"{domain}" + (f" · {path_label}" if path_label else "")

    return {
        "summit_title": summit_title,
        "playlist_id": _stable_id(sitemap_url + path_prefix),
        "entries": entries,
        "skipped": skipped,
        "content_type": "series",
    }
