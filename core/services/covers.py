"""来源封面拉取与本地缓存服务（供 /api/v1/sources 与 /api/v1/sources/cover 使用）。

缓存只写在 SPARK_HOME/cache/covers/，不写笔记库。
外发规则：
- UA 只写 Spark/1.0，不带任何身份信息、不带 Cookie；
- 单次请求超时 10 秒、最大 2 MB；
- 图片下载只收 image/*；
- 只跟随 http/https 跳转（最多 5 次）；
- 不连回环、私有、链路本地等非公网地址（跳转后的地址也查）；
- 每轮最多拉取 20 个来源，一次一个；服务运行期间定期跑，直到补齐；
- 已缓存的 30 天后刷新；失败的 7 天内不重试；
- 会议（kind == "summit"）不取封面；
- 图片短边小于 120px、长宽比超过 1.3、.ico、SVG 都不收，换下一个候选，都不行就用首字母色块。
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import hashlib
import ipaddress
import json
import os
import socket
import struct
import re
import sys
import threading
import time
from typing import Callable, Iterable, Optional
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from core import paths as core_paths
from core import sources as core_sources
from core import vault as core_vault

TIMEOUT_SECONDS = 10
TOTAL_DEADLINE_SECONDS = 30  # 一次请求从发出到读完的总时长上限，防慢速服务器一直占住后台线程
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_META_BYTES = 4 * 1024 * 1024  # YouTube 频道页约 1.4 MB
MAX_REDIRECTS = 5
MAX_PER_ROUND = 20
REFRESH_INTERVAL_SECONDS = 30 * 86400
FAILURE_COOLDOWN_SECONDS = 7 * 86400
MIN_COVER_SIDE = 120
MAX_ASPECT_RATIO = 1.3
ROUND_GAP_SECONDS = 10 * 60  # 还有没补的：10 分钟后再跑一轮
IDLE_GAP_SECONDS = 6 * 3600  # 都补齐了：6 小时后再看一次（新订阅、30 天刷新）
BACKGROUND_PAUSE_SECONDS = 2.0  # 后台一轮里两个来源之间停一下

# 只有测试会打开：允许连本机临时 HTTPServer
ALLOW_PRIVATE_HOSTS = False

INDEX_VERSION = 1

_APPLE_ID_RE = re.compile(r"/id(\d+)")
_ITUNES_IMAGE_RE = re.compile(r"<itunes:image\b[^>]*\bhref=[\"']([^\"']+)[\"']", re.IGNORECASE)
_RSS_IMAGE_URL_RE = re.compile(r"<image\b[^>]*>.*?<url\b[^>]*>\s*([^<\s][^<]*?)\s*</url>", re.IGNORECASE | re.DOTALL)
_SIZE_RE = re.compile(r"(\d+)\s*[xX]\s*(\d+)")

# SVG 可能带脚本，.ico 是小图标：都不当封面
_REJECTED_CONTENT_TYPES = {"image/svg+xml", "image/x-icon", "image/vnd.microsoft.icon", "image/ico"}

_INDEX_LOCK = threading.Lock()
_BG_LOCK = threading.Lock()
_BG_RUNNING = False
_BG_STOP = threading.Event()


class CoverFetchError(RuntimeError):
    """拉取封面或元信息失败时的明确原因。"""


@dataclass(frozen=True)
class FetchResponse:
    url: str
    status: int
    content_type: str
    body: bytes


Fetcher = Callable[..., FetchResponse]


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _check_public_host(host: str) -> None:
    """拒绝回环、私有、链路本地等非公网地址：封面地址来自外部网页，不能拿来访问本机或局域网。"""
    if ALLOW_PRIVATE_HOSTS:
        return
    if not host:
        raise CoverFetchError("链接缺少主机名")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise CoverFetchError(f"解析主机失败：{host}") from e
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as e:
            raise CoverFetchError(f"无法识别的地址：{addr}") from e
        if not ip.is_global:
            raise CoverFetchError(f"拒绝访问非公网地址：{host}")


def _check_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        raise CoverFetchError(f"不支持的链接协议：{scheme or '空'}")
    _check_public_host(parsed.hostname or "")
    return url


def _clean_content_type(raw: Optional[str]) -> str:
    if not raw:
        return ""
    return raw.split(";", 1)[0].strip().lower()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """只允许跟随 http/https 跳转，并限制最大跳转次数。"""

    def __init__(self, max_redirects: int = MAX_REDIRECTS):
        super().__init__()
        self._max_redirects = max_redirects

    def http_error_302(self, req, fp, code, msg, headers):
        loc = headers.get("location") or headers.get("uri") or ""
        if loc:
            target = urllib.parse.urljoin(req.full_url, loc.strip())
            parsed = urllib.parse.urlparse(target)
            scheme = (parsed.scheme or "").lower()
            if scheme not in ("http", "https") or not parsed.netloc:
                raise CoverFetchError(f"拒绝跳转到非 http/https 协议：{scheme or '空'}")
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(target)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.netloc:
            raise CoverFetchError(f"拒绝跳转到非 http/https 协议：{scheme or '空'}")
        _check_public_host(parsed.hostname or "")
        count = getattr(req, "_spark_redirects", 0) + 1
        if count > self._max_redirects:
            raise CoverFetchError(f"跳转次数超过上限（{self._max_redirects}）")
        new_req = urllib.request.Request(
            target,
            headers={"User-Agent": core_sources.user_agent_for(target)},
            method="GET",
        )
        new_req._spark_redirects = count  # type: ignore[attr-defined]
        return new_req


def default_fetch(
    url: str,
    *,
    timeout: float = TIMEOUT_SECONDS,
    max_bytes: int = MAX_META_BYTES,
    expect_image: bool = False,
) -> FetchResponse:
    """按外发规则发起单次 GET：UA 按 core/user_agent.py（默认 Spark/1.0）、超时 10s、限大小、只跟随 http/https。"""
    _check_http_url(url)
    deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
    opener = urllib.request.build_opener(_SafeRedirectHandler(MAX_REDIRECTS))
    req = urllib.request.Request(url, headers={"User-Agent": core_sources.user_agent_for(url)}, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl() or url
            _check_http_url(final_url)
            status = getattr(resp, "status", 200) or 200
            ct = _clean_content_type(resp.headers.get("Content-Type"))
            if expect_image and not ct.startswith("image/"):
                raise CoverFetchError(f"响应类型不是图片：{ct or '未知'}")
            cl_raw = resp.headers.get("Content-Length")
            if cl_raw is not None:
                try:
                    if int(cl_raw) > max_bytes:
                        raise CoverFetchError(f"响应超过大小上限（{max_bytes} 字节）")
                except ValueError:
                    pass
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if time.monotonic() > deadline:
                    raise CoverFetchError(f"请求超过总时长上限（{TOTAL_DEADLINE_SECONDS} 秒）")
                if total > max_bytes:
                    raise CoverFetchError(f"响应超过大小上限（{max_bytes} 字节）")
                chunks.append(chunk)
            body = b"".join(chunks)
            if expect_image and not body:
                raise CoverFetchError("图片内容为空")
            return FetchResponse(url=final_url, status=status, content_type=ct, body=body)
    except CoverFetchError:
        raise
    except urllib.error.HTTPError as e:
        raise CoverFetchError(f"HTTP {e.code}") from e
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        raise CoverFetchError(f"网络错误：{reason}") from e
    except TimeoutError as e:
        raise CoverFetchError("请求超时") from e
    except OSError as e:
        raise CoverFetchError(f"网络错误：{e}") from e


def image_size(data: bytes) -> Optional[tuple[int, int]]:
    """只用标准库读 PNG / JPEG / GIF / WebP / AVIF 文件头里的宽高；认不出返回 None。"""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L" and data[20:21] == b"\x2f":
            b = data[21:25]
            w = 1 + (((b[1] & 0x3F) << 8) | b[0])
            h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
            return w, h
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
        return None
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            i += 2 + seg_len
        return None
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        j = data.find(b"ispe")
        if j != -1 and j + 16 <= len(data):
            return struct.unpack(">II", data[j + 8:j + 16])
    return None


def check_cover_image(content_type: str, body: bytes) -> None:
    """封面的尺寸要求：不收 SVG、.ico；认得出宽高；短边至少 120px；长宽比不超过 1.3（网格里是正方形）。"""
    if content_type in _REJECTED_CONTENT_TYPES or body[:4] == b"\x00\x00\x01\x00":
        raise CoverFetchError(f"不收这种图片：{content_type or '图标'}")
    size = image_size(body)
    if not size:
        raise CoverFetchError("认不出图片尺寸")
    w, h = size
    if min(w, h) < MIN_COVER_SIDE:
        raise CoverFetchError(f"图片太小：{w}×{h}")
    if max(w, h) / max(1, min(w, h)) > MAX_ASPECT_RATIO:
        raise CoverFetchError(f"图片不是近似正方形：{w}×{h}")


def is_youtube_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").lower()
    return host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be") or host.endswith(".youtube.com")


def classify_source(url: str, *, kind: str = "", source_type: str = "") -> str:
    """按订阅 url 与类型判断封面取法：summit / apple_podcast / youtube / podcast_rss / website / none。"""
    if kind == "summit":
        return "summit"
    if not url or not isinstance(url, str):
        return "none"
    parsed = urllib.parse.urlparse(url.strip())
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc:
        return "none"
    if core_sources.is_apple_podcast_url(url):
        return "apple_podcast"
    if is_youtube_url(url):
        return "youtube"
    if source_type == "rss" or core_sources.is_rss_url(url):
        # 信息订阅的 RSS 先取频道图，取不到再看网站首页
        return "feed" if kind == "track" else "podcast_rss"
    return "website"


class _HtmlCoverParser(HTMLParser):
    """提取 HTML 里的 apple-touch-icon 与 og:image，不取 16px favicon。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.touch_icons: list[tuple[int, str]] = []
        self.og_images: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t == "link":
            rel_tokens = set(attr_map.get("rel", "").lower().split())
            href = attr_map.get("href", "")
            if href and ({"apple-touch-icon", "apple-touch-icon-precomposed"} & rel_tokens):
                size_score = 0
                m = _SIZE_RE.search(attr_map.get("sizes", ""))
                if m:
                    size_score = max(int(m.group(1)), int(m.group(2)))
                self.touch_icons.append((size_score, href))
        elif t == "meta":
            prop = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "")
            if prop == "og:image" and content:
                self.og_images.append(content)


def _extract_rss_image(xml_bytes: bytes, base_url: str) -> Optional[str]:
    """播客 RSS：优先频道 <itunes:image href>，没有再取频道 <image><url>。"""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        text = xml_bytes.decode("utf-8", errors="replace")
        head = re.split(r"<item\b", text, maxsplit=1, flags=re.IGNORECASE)[0]
        m = _ITUNES_IMAGE_RE.search(head)
        if m and m.group(1).strip():
            return urllib.parse.urljoin(base_url, m.group(1).strip())
        m = _RSS_IMAGE_URL_RE.search(head)
        if m and m.group(1).strip():
            return urllib.parse.urljoin(base_url, m.group(1).strip())
        return None

    channel = root.find("channel")
    if channel is None:
        for child in root:
            if child.tag.lower().endswith("channel"):
                channel = child
                break
    container = channel if channel is not None else root

    # 1. 频道级 <itunes:image href="..."/>
    for child in container:
        tag = child.tag.lower()
        if tag.endswith("}image") or tag == "itunes:image":
            href = (child.attrib.get("href") or "").strip()
            if href:
                return urllib.parse.urljoin(base_url, href)

    # 2. 频道级 <image><url>...</url></image>
    for child in container:
        tag = child.tag.lower()
        if tag == "image" or tag.endswith("}image"):
            for sub in child:
                if sub.tag.lower() == "url" or sub.tag.lower().endswith("}url"):
                    val = (sub.text or "").strip()
                    if val:
                        return urllib.parse.urljoin(base_url, val)
    return None


def _html_candidates(html_bytes: bytes, base_url: str, *, mode: str) -> list[str]:
    parser = _HtmlCoverParser()
    parser.feed(html_bytes.decode("utf-8", errors="replace"))
    out: list[str] = []
    if mode == "website":
        # apple-touch-icon 按标注尺寸从大到小，再是 og:image；不取普通 favicon
        for _, href in sorted(parser.touch_icons, key=lambda x: -x[0]):
            out.append(urllib.parse.urljoin(base_url, href))
    for og in parser.og_images:
        out.append(urllib.parse.urljoin(base_url, og))
    return out


def _parse_html_cover(html_bytes: bytes, base_url: str, *, mode: str) -> Optional[str]:
    found = _html_candidates(html_bytes, base_url, mode=mode)
    return found[0] if found else None


_YT_CHANNEL_PATH_RE = re.compile(r"^/(@[^/]+|channel/UC[\w-]{22}|c/[^/]+|user/[^/]+)")
_YT_BROWSE_ID_RE = re.compile(r'"browseId":"(UC[\w-]{22})"')
_YT_CHANNEL_ID_RE = re.compile(r'"channelId":"(UC[\w-]{22})"')


def _youtube_channel_page(url: str, fetch: Fetcher) -> str:
    """YouTube 链接 → 频道页地址。播放列表和单个视频先找到所属频道，取频道头像，不用视频截图。"""
    parsed = urllib.parse.urlparse(url)
    m = _YT_CHANNEL_PATH_RE.match(parsed.path or "")
    if m:
        return f"https://www.youtube.com/{m.group(1)}"
    qs = urllib.parse.parse_qs(parsed.query or "")
    playlist = (qs.get("list") or [""])[0]
    if playlist:
        page = f"https://www.youtube.com/playlist?list={urllib.parse.quote(playlist)}"
        pattern = _YT_BROWSE_ID_RE
    else:
        page = url  # 单个视频（没带 list）
        pattern = _YT_CHANNEL_ID_RE
    resp = fetch(page, timeout=TIMEOUT_SECONDS, max_bytes=MAX_META_BYTES, expect_image=False)
    found = pattern.search(resp.body.decode("utf-8", errors="replace"))
    if not found:
        raise CoverFetchError("找不到这个 YouTube 链接所属的频道")
    return f"https://www.youtube.com/channel/{found.group(1)}"


def _site_homepage(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/"


def discover_cover_candidates(
    url: str,
    *,
    kind: str = "",
    source_type: str = "",
    fetcher: Optional[Fetcher] = None,
) -> list[str]:
    """按来源类型找封面图片地址，按优先顺序返回候选；会议返回空列表。网络/解析异常抛 CoverFetchError。"""
    fetch = fetcher or default_fetch
    source_kind = classify_source(url, kind=kind, source_type=source_type)
    if source_kind in ("summit", "none"):
        return []

    if source_kind == "apple_podcast":
        m = _APPLE_ID_RE.search(url)
        if not m:
            raise CoverFetchError("Apple Podcasts 链接缺少节目 id")
        lookup_url = f"https://itunes.apple.com/lookup?id={m.group(1)}&entity=podcast"
        resp = fetch(lookup_url, timeout=TIMEOUT_SECONDS, max_bytes=MAX_META_BYTES, expect_image=False)
        try:
            data = json.loads(resp.body.decode("utf-8", errors="replace"))
        except ValueError as e:
            raise CoverFetchError("Apple Podcasts lookup 返回非 JSON") from e
        results = data.get("results") or []
        art = (results[0].get("artworkUrl600") or "").strip() if results else ""
        return [art] if art else []

    if source_kind == "podcast_rss":
        resp = fetch(url, timeout=TIMEOUT_SECONDS, max_bytes=MAX_META_BYTES, expect_image=False)
        img = _extract_rss_image(resp.body, resp.url)
        return [img] if img else []

    if source_kind == "youtube":
        page = _youtube_channel_page(url, fetch)
        resp = fetch(page, timeout=TIMEOUT_SECONDS, max_bytes=MAX_META_BYTES, expect_image=False)
        return _html_candidates(resp.body, resp.url, mode="youtube")

    out: list[str] = []
    if source_kind == "feed":
        try:
            resp = fetch(url, timeout=TIMEOUT_SECONDS, max_bytes=MAX_META_BYTES, expect_image=False)
            img = _extract_rss_image(resp.body, resp.url)
            if img:
                out.append(img)
        except CoverFetchError:
            pass  # 频道图取不到，接着看网站首页
    try:
        resp = fetch(_site_homepage(url), timeout=TIMEOUT_SECONDS, max_bytes=MAX_META_BYTES, expect_image=False)
        out.extend(_html_candidates(resp.body, resp.url, mode="website"))
    except CoverFetchError:
        if not out:
            raise
    return out


def discover_cover_url(
    url: str,
    *,
    kind: str = "",
    source_type: str = "",
    fetcher: Optional[Fetcher] = None,
) -> Optional[str]:
    """第一个候选封面地址；会议或没有候选返回 None。"""
    found = discover_cover_candidates(url, kind=kind, source_type=source_type, fetcher=fetcher)
    return found[0] if found else None


# --------------------------------------------------------------------------
# 本地缓存读写（只写 SPARK_HOME/cache/covers/，不碰笔记库）
# --------------------------------------------------------------------------


def cache_dir(spark_home: Optional[str] = None) -> str:
    home = spark_home or core_paths.spark_home()
    return os.path.join(home, "cache", "covers")


def index_path(spark_home: Optional[str] = None) -> str:
    return os.path.join(cache_dir(spark_home), "index.json")


def _load_index_unlocked(spark_home: Optional[str] = None) -> dict:
    path = index_path(spark_home)
    if not os.path.isfile(path):
        return {"version": INDEX_VERSION, "items": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": INDEX_VERSION, "items": {}}


def _save_index_unlocked(data: dict, spark_home: Optional[str] = None) -> None:
    folder = cache_dir(spark_home)
    os.makedirs(folder, exist_ok=True)
    path = index_path(spark_home)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _cover_filename(rel: str) -> str:
    """每个来源固定一个文件名，刷新时原地覆盖，不用删旧文件。图片类型记在索引里。"""
    digest = hashlib.sha256(_nfc(rel).encode("utf-8")).hexdigest()[:20]
    return f"{digest}.img"


def _safe_cached_file(filename: str, spark_home: Optional[str] = None) -> Optional[str]:
    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        return None
    folder = os.path.realpath(cache_dir(spark_home))
    target = os.path.realpath(os.path.join(folder, filename))
    if not target.startswith(folder.rstrip(os.sep) + os.sep):
        return None
    return target if os.path.isfile(target) else None


def get_cover(rel: str, *, spark_home: Optional[str] = None) -> Optional[tuple[str, str]]:
    """若该来源已有本地缓存封面，返回 (绝对文件路径, content_type)，否则返回 None。"""
    if not rel:
        return None
    key = _nfc(rel)
    if spark_home is None:     # 用户自选的图标在设置目录，优先于抓来的封面（会议也一样）
        from core import source_icons
        own = source_icons.png_path(key)
        if own:
            return own, "image/png"
    with _INDEX_LOCK:
        entry = _load_index_unlocked(spark_home).get("items", {}).get(key)
    if not isinstance(entry, dict):
        return None
    filename = entry.get("file") or ""
    path = _safe_cached_file(filename, spark_home)
    if not path:
        return None
    ct = entry.get("content_type") or "application/octet-stream"
    return path, ct


def has_cover(rel: str, *, spark_home: Optional[str] = None) -> bool:
    return get_cover(rel, spark_home=spark_home) is not None


def cover_rels(*, spark_home: Optional[str] = None) -> set[str]:
    """有缓存封面的全部来源（NFC）。列来源时只读一次索引，不按来源逐个读。"""
    with _INDEX_LOCK:
        items = _load_index_unlocked(spark_home).get("items", {})
    out: set[str] = set()
    for key, entry in items.items():
        if isinstance(entry, dict) and _safe_cached_file(entry.get("file") or "", spark_home):
            out.add(_nfc(key))
    if spark_home is None:
        from core import source_icons
        out |= source_icons.covered()
    return out


def _needs_fetch(entry: Optional[dict], *, spark_home: Optional[str], now: float) -> bool:
    if not isinstance(entry, dict):
        return True
    failed_at = entry.get("failed_at")
    if isinstance(failed_at, (int, float)) and (now - failed_at) < FAILURE_COOLDOWN_SECONDS:
        return False
    filename = entry.get("file") or ""
    fetched_at = entry.get("fetched_at")
    if filename and _safe_cached_file(filename, spark_home):
        if isinstance(fetched_at, (int, float)) and (now - fetched_at) < REFRESH_INTERVAL_SECONDS:
            return False
    return True


def fetch_and_cache_one(
    rel: str,
    url: str,
    *,
    kind: str = "",
    source_type: str = "",
    spark_home: Optional[str] = None,
    fetcher: Optional[Fetcher] = None,
    now: Optional[float] = None,
) -> tuple[bool, str]:
    """拉取并缓存单个来源的封面。返回 (是否成功, 失败原因或空串)。"""
    fetch = fetcher or default_fetch
    ts = time.time() if now is None else float(now)
    key = _nfc(rel)

    try:
        candidates = discover_cover_candidates(url, kind=kind, source_type=source_type, fetcher=fetch)
        if not candidates:
            raise CoverFetchError("未找到封面地址")
        img_resp = None
        image_url = ""
        reasons: list[str] = []
        seen: set[str] = set()
        for cand in candidates:
            if cand in seen:
                continue
            seen.add(cand)
            try:
                resp = fetch(cand, timeout=TIMEOUT_SECONDS, max_bytes=MAX_IMAGE_BYTES, expect_image=True)
                cand_ct = _clean_content_type(resp.content_type)
                if not cand_ct.startswith("image/"):
                    raise CoverFetchError(f"响应类型不是图片：{cand_ct or '未知'}")
                if not resp.body:
                    raise CoverFetchError("图片内容为空")
                if len(resp.body) > MAX_IMAGE_BYTES:
                    raise CoverFetchError(f"图片超过大小上限（{MAX_IMAGE_BYTES} 字节）")
                check_cover_image(cand_ct, resp.body)
            except CoverFetchError as e:
                reasons.append(str(e))
                continue
            img_resp, image_url = resp, cand
            break
        if img_resp is None:
            raise CoverFetchError("；".join(reasons) or "未找到封面地址")
        ct = _clean_content_type(img_resp.content_type)

        folder = cache_dir(spark_home)
        os.makedirs(folder, exist_ok=True)
        filename = _cover_filename(key)
        dest = os.path.join(folder, filename)
        tmp = f"{dest}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "wb") as f:
            f.write(img_resp.body)
        os.replace(tmp, dest)

        with _INDEX_LOCK:
            index = _load_index_unlocked(spark_home)
            index["items"][key] = {
                "file": filename,
                "content_type": ct,
                "source_url": url,
                "image_url": img_resp.url or image_url,
                "fetched_at": ts,
                "failed_at": None,
                "error": "",
            }
            _save_index_unlocked(index, spark_home)
        return True, ""
    except Exception as e:  # noqa: BLE001
        reason = str(e) or type(e).__name__
        with _INDEX_LOCK:
            index = _load_index_unlocked(spark_home)
            prev = index["items"].get(key)
            keep_file = prev.get("file", "") if isinstance(prev, dict) else ""
            keep_ct = prev.get("content_type", "") if isinstance(prev, dict) else ""
            keep_fetched = prev.get("fetched_at") if isinstance(prev, dict) else None
            keep_img_url = prev.get("image_url", "") if isinstance(prev, dict) else ""
            index["items"][key] = {
                "file": keep_file,
                "content_type": keep_ct,
                "source_url": url,
                "image_url": keep_img_url,
                "fetched_at": keep_fetched,
                "failed_at": ts,
                "error": reason,
            }
            _save_index_unlocked(index, spark_home)
        return False, reason


def refresh_covers(
    targets: Iterable[dict],
    *,
    spark_home: Optional[str] = None,
    fetcher: Optional[Fetcher] = None,
    max_count: int = MAX_PER_ROUND,
    now: Optional[float] = None,
    pause: float = 0.0,
    stop: Optional[threading.Event] = None,
) -> dict:
    """顺序补拉一轮来源封面，一次一个，每轮最多 max_count 个（默认 20）。

    targets 每项需含 rel、url，可选 kind、source_type。不按 output_dir 或 folder 写任何笔记库文件。
    """
    ts = time.time() if now is None else float(now)
    attempted = 0
    succeeded = 0
    failed = 0
    skipped = 0
    failures: list[dict] = []

    for item in targets:
        if attempted >= max_count or (stop is not None and stop.is_set()):
            break
        rel = (item.get("rel") or "").strip()
        url = (item.get("url") or "").strip()
        kind = (item.get("kind") or "").strip()
        source_type = (item.get("source_type") or "").strip()
        if not rel or not url or classify_source(url, kind=kind, source_type=source_type) in ("summit", "none"):
            skipped += 1
            continue
        key = _nfc(rel)
        with _INDEX_LOCK:
            entry = _load_index_unlocked(spark_home).get("items", {}).get(key)
        if not _needs_fetch(entry, spark_home=spark_home, now=ts):
            skipped += 1
            continue
        if attempted and pause > 0 and stop is not None and stop.wait(pause):
            break
        attempted += 1
        ok, err = fetch_and_cache_one(
            rel,
            url,
            kind=kind,
            source_type=source_type,
            spark_home=spark_home,
            fetcher=fetcher,
            now=ts,
        )
        if ok:
            succeeded += 1
        else:
            failed += 1
            failures.append({"rel": rel, "url": url, "error": err})

    return {
        "attempted": attempted,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "failures": failures,
        "more": attempted >= max_count,
    }


def _vault_cover_targets(vault_root: Optional[str] = None) -> list[dict]:
    """从当前笔记库的可见来源与订阅列表拼出待补封面清单（只读）。"""
    from core.services import sources as sources_service

    root = vault_root or core_vault.vault_root()
    subs = sources_service._subscriptions_by_folder(root)
    targets: list[dict] = []
    for src in sources_service.list_sources(root):
        if src.get("kind") == "summit":
            continue
        rel = src["rel"]
        sub = subs.get(_nfc(f"{core_vault.SPARK_DIRNAME}/{rel}")) or {}
        url = (sub.get("url") or "").strip()
        if not url:
            continue
        targets.append({
            "rel": rel,
            "url": url,
            "kind": sub.get("kind") or src.get("kind") or "",
            "source_type": sub.get("source_type") or src.get("source_type") or "",
        })
    # 播客先补：目录页最先看的是它们
    targets.sort(key=lambda t: 0 if t["kind"] in ("series", "podcast") else 1)
    return targets


def refresh_vault_covers(
    vault_root: Optional[str] = None,
    *,
    spark_home: Optional[str] = None,
    fetcher: Optional[Fetcher] = None,
    max_count: int = MAX_PER_ROUND,
    now: Optional[float] = None,
    pause: float = 0.0,
    stop: Optional[threading.Event] = None,
) -> dict:
    return refresh_covers(
        _vault_cover_targets(vault_root),
        spark_home=spark_home,
        fetcher=fetcher,
        max_count=max_count,
        now=now,
        pause=pause,
        stop=stop,
    )


def start_background_refresh(vault_root: Optional[str] = None) -> bool:
    """服务启动后在后台线程定期补封面，不阻塞启动。

    每轮最多 20 个，两个来源之间停 2 秒。一轮补满 20 个说明还有没补的，10 分钟后再跑；
    没有要补的就 6 小时后再看（新加的订阅、到 30 天要刷新的）。已有线程在跑时返回 False。
    """
    global _BG_RUNNING
    with _BG_LOCK:
        if _BG_RUNNING:
            return False
        _BG_RUNNING = True
        _BG_STOP.clear()

    def _worker():
        global _BG_RUNNING
        try:
            while not _BG_STOP.is_set():
                gap = IDLE_GAP_SECONDS
                try:
                    res = refresh_vault_covers(vault_root, pause=BACKGROUND_PAUSE_SECONDS, stop=_BG_STOP)
                    if isinstance(res, dict) and res.get("more"):
                        gap = ROUND_GAP_SECONDS
                except Exception as e:  # noqa: BLE001
                    print(f"来源封面后台刷新出错：{type(e).__name__}: {e}", file=sys.stderr)
                if _BG_STOP.wait(gap):
                    break
        finally:
            with _BG_LOCK:
                _BG_RUNNING = False

    t = threading.Thread(target=_worker, name="spark-cover-refresh", daemon=True)
    t.start()
    return True


def stop_background_refresh() -> None:
    """让后台补封面的线程在当前来源做完后退出（测试和关服务时用）。"""
    _BG_STOP.set()
