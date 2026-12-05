"""HTML → Markdown（手机 Shared/Clipper.swift 里 HTMLToMarkdown、ClipTidy、Clipper.dropAds、container 的 Python 移植）。

电脑端批量抓取要和手机剪藏出同样的正文：段落、标题、加粗、列表、引用、代码、链接、图片。
逐条照 Swift 写，输出要逐字一样；tests/test_html_markdown.py 用同一张用例表（tests/fixtures/html_markdown_cases.json）
跑这里，也用 swiftc 编 Clipper.swift 跑 Swift，两边都要对上。

和 Swift 的几处差别要特别照顾：
- Swift 的 \\s、\\S 是 ICU 的（[\\t\\n\\f\\r\\p{Z}]），Python 的 \\s 还多收 \\x0b、\\x1c-\\x1f、\\x85；下面用 _S 自己写。
- Swift 按 Character（字形簇）数，Python 按码位数；要数字数的地方（≤40 字的推广语、行首符号）用 _graphemes。
  链接、引用的起点偏移只在 out 末尾记、末尾用，按码位记（和 Swift 一致，除非起点刚好切在一个字形簇中间）。
- Swift 的「\\r\\n」是一个 Character：hasSuffix("\\n")、split("\\n") 都认不出它里面的 \\n，这里照样处理。
- URL(string:relativeTo:) 是 Foundation 的：绝对地址原样保留（不去 ./..、不改大小写），相对地址才合并；空格、非 ASCII 按百分号编码；
  主机名里的非 ASCII 转 punycode。
电脑端批量抓取信息文章（core/sources.fetch_source_article）、存链接和补抓（core/clip_capture.fetch_article）用它。"""

import re
import unicodedata
from urllib.parse import urljoin

from core import clips

MAX_IMAGES = 60   # Clipper.maxImages

# ICU 的 \s：[\t-\r\x85\p{Z}]。\p{Z} = Zs + Zl + Zp。下面全用转义写，别让编辑器把不可见字符吞掉
_Z = "\u0020\u00a0\u1680" + "".join(chr(c) for c in range(0x2000, 0x200b)) + "\u2028\u2029\u202f\u205f\u3000"
_S = "\t\n\x0b\x0c\r\x85" + _Z       # 放进 [] 里用（实测 ICU 的 \s 含 \x0b、\x85，不含 \x1c-\x1f）
_RE_S = re.compile(f"[{_S}]+")
# ICU 的 $：串尾，或串尾那个行结束符前面；. 不匹配行结束符
_LT = "\n\x0b\x0c\r\x85\u2028\u2029"
_EOL = f"(?:\r\n|[{_LT}])?\\Z"
# Foundation 的 CharacterSet.whitespaces（Zs + 制表符 + U+200B，实测）、.whitespacesAndNewlines（再加换行类）
_WS = "\t\u0020\u00a0\u1680" + "".join(chr(c) for c in range(0x2000, 0x200c)) + "\u202f\u205f\u3000"
_WSNL = _WS + "\n\x0b\x0c\r\x85\u2028\u2029"

_BLOCK_TAGS = {"p", "div", "section", "article", "header", "footer", "figure", "figcaption", "table", "tr", "ul", "ol", "dl",
               "dd", "dt", "center", "main", "aside", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "hr", "li"}
_SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "form", "button", "select", "textarea", "template", "nav",
              "mpprofile", "mp-common-profile", "qqmusic", "mpvoice"}
_ANCHOR_GLYPHS = {"#", "¶", "§", "🔗", "#️⃣"}

_RE_TAG = re.compile(r"<!--[\s\S]*?-->|<(/?)([a-zA-Z][a-zA-Z0-9-]*)([^>]*)>")
_RE_AVATAR = re.compile(r"(avatar|byline|author-info|author-card|news__source)", re.I)
_RE_IMAGE_CLASS = re.compile(r"(image|img|picture|photo)", re.I)

# Swift Dictionary 遍历是无序的（每次启动不一样）：「&amp;lt;」这类套着的写法 Swift 自己每次结果不同，用例里避开。
# 这里把 &amp; 放最后，当成正常的单次解码
_NAMED = [("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", "\""), ("&#39;", "'"), ("&apos;", "'"),
          ("&ldquo;", "“"), ("&rdquo;", "”"), ("&lsquo;", "‘"), ("&rsquo;", "’"), ("&mdash;", "—"), ("&hellip;", "…"),
          ("&middot;", "·"), ("&amp;", "&")]
_RE_NUMERIC = re.compile(r"&#(x?)([0-9a-fA-F]+);")


# ---------------------------------------------------------------- Swift 字符串行为

def _trim(s: str, chars: str = _WS) -> str:
    return s.strip(chars)


def _ends_nl(s: str) -> bool:
    """Swift 的 out.hasSuffix("\\n")：末尾是「\\r\\n」（一个 Character）时不算。"""
    return s.endswith("\n") and not s.endswith("\r\n")


def _ends_nlnl(s: str) -> bool:
    return s.endswith("\n\n") and not s.endswith("\r\n\n")


def _split_lines(s: str) -> list[str]:
    """Swift 的 split(separator: "\\n", omittingEmptySubsequences: false)：「\\r\\n」不拆。"""
    return re.split(r"(?<!\r)\n", s)


def _extends(c: str) -> bool:
    o = ord(c)
    return (unicodedata.category(c) in ("Mn", "Me", "Mc") or o in (0x200C, 0x200D)
            or 0x1F3FB <= o <= 0x1F3FF or 0xE0020 <= o <= 0xE007F)


def _graphemes(s: str) -> list[str]:
    """字形簇（够用的近似）：组合记号、变体选择符、肤色、ZWJ 连起来的表情、国旗、\\r\\n。"""
    out: list[str] = []
    i, n = 0, len(s)
    while i < n:
        j = i + 1
        if s[i] == "\r" and j < n and s[j] == "\n":
            j += 1
        elif 0x1F1E6 <= ord(s[i]) <= 0x1F1FF and j < n and 0x1F1E6 <= ord(s[j]) <= 0x1F1FF:
            j += 1
            while j < n and _extends(s[j]):
                j += 1
        elif unicodedata.category(s[i]) not in ("Cc", "Zl", "Zp"):
            while j < n and _extends(s[j]):
                if s[j] == "\u200d" and j + 1 < n and (ord(s[j + 1]) >= 0x1F000 or unicodedata.category(s[j + 1]) == "So"):
                    j += 1
                j += 1
        out.append(s[i:j])
        i = j
    return out


def _boundary(s: str, pos: int) -> int:
    """记起点时 out 有 pos 个码位；Swift 记的是字形簇个数，之后追加的字可能并进最后那个簇（ZWJ、组合记号），
    这时 Swift 的起点在并完以后的簇尾。返回 s 里从 pos 往后第一个字形簇边界。"""
    if pos <= 0 or pos >= len(s):
        return pos
    lo = max(0, pos - 64)
    at = lo
    for g in _graphemes(s[lo:pos + 64]):
        at += len(g)
        if at >= pos:
            return at
    return pos


# ---------------------------------------------------------------- URL（Foundation URL(string:relativeTo:)）

_RE_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_UNSAFE = set(" \"<>\\^`{|}")


def _encode(s: str, keep: str = "") -> str:
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "%":
            if re.match(r"%[0-9A-Fa-f]{2}", s[i:i + 3]):
                out.append(s[i:i + 3])
                i += 3
                continue
            out.append("%25")
        elif ord(c) < 0x21 or ord(c) == 0x7F or ord(c) > 0x7E or c in _UNSAFE:
            out.append("".join(f"%{b:02X}" for b in c.encode("utf-8")))
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _encode_ref(ref: str) -> "str | None":
    """百分号编码 + 主机名转 punycode；不合法（比如端口不是数字）返回 None。"""
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*:)?(//)([^/?#]*)(.*)$", ref, re.S)
    if not m:
        return _encode(ref)
    scheme, slashes, auth, rest = m.group(1) or "", m.group(2), m.group(3), m.group(4)
    userinfo, _, hostport = auth.rpartition("@")
    hm = re.match(r"^(\[[^\]]*\]|[^:]*)(?::(.*))?$", hostport, re.S)
    host, port = (hm.group(1), hm.group(2)) if hm else (hostport, None)
    if port is not None and not re.fullmatch(r"[0-9]*", port):
        return None
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    return scheme + slashes + (_encode(userinfo) + "@" if userinfo or "@" in auth else "") + host + (":" + port if port is not None else "") + _encode(rest)


def resolve(ref: str, base: str) -> "str | None":
    """URL(string: ref, relativeTo: base)?.absoluteURL.absoluteString。"""
    if not ref:
        return None
    enc = _encode_ref(ref)
    if enc is None:
        return None
    if _RE_SCHEME.match(enc):
        return enc
    if re.match(r"^//(?:[/?#]|$)", enc):    # 「//」后面没有主机名：Foundation 只补协议，urljoin 会当成没写
        return _scheme(base) + ":" + enc
    try:
        return urljoin(base, enc)
    except ValueError:
        return None


def _scheme(url: str) -> str:
    m = _RE_SCHEME.match(url)
    return m.group(1) if m else ""


def _query_item(url: str, name: str) -> "str | None":
    """URLComponents.queryItems.first { $0.name == name }?.value：没有这一项或这一项没有「=」是 None，「wx_fmt=」是空串。"""
    from urllib.parse import unquote, urlsplit
    q = urlsplit(url).query
    if not q:
        return None
    for item in q.split("&"):
        k, eq, v = item.partition("=")
        if unquote(k) == name:
            return unquote(v) if eq else None
    return None


def _path_extension(url: str) -> str:
    """NSString.pathExtension：最后一段里最后一个「.」后面的部分；「.jpg」「a.」没有扩展名；末尾的「/」不算。"""
    from urllib.parse import unquote, urlsplit
    path = unquote(urlsplit(url).path).rstrip("/")
    last = path.rsplit("/", 1)[-1]
    i = last.rfind(".")
    return last[i + 1:] if i > 0 and i < len(last) - 1 else ""


def _swift_int(s: str) -> "int | None":
    if not re.fullmatch(r"[+-]?[0-9]+", s):
        return None
    v = int(s)
    return v if -(1 << 63) <= v < (1 << 63) else None


def _swift_double(s: str) -> "float | None":
    if re.fullmatch(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", s) or re.fullmatch(r"(?i)[+-]?(?:inf|infinity|nan)", s):
        return float(s)
    return None


# ---------------------------------------------------------------- 实体

def decode_entities(s: str) -> str:
    if "&" not in s:
        return s
    out = s
    for k, v in _NAMED:
        if k in out:
            out = out.replace(k, v)
    if "&#" not in out:
        return out

    def num(m):
        n = m.group(2)
        if not (m.group(1) or n.isdigit() and n.isascii()):
            return ""        # 「&#4a;」这类十进制里混了字母的：Swift 解析不出来，整段丢掉
        v = int(n, 16 if m.group(1) else 10)
        if v > 0xFFFFFFFF or v > 0x10FFFF or 0xD800 <= v <= 0xDFFF:
            return ""
        return chr(v)
    return _RE_NUMERIC.sub(num, out)


def _first(pattern: str, s: str) -> "str | None":
    m = re.search(pattern, s, re.I)
    return m.group(1) if m and m.lastindex else None


def _attr(name: str, attrs: str) -> "str | None":
    s = _S
    a = _first(f'{name}[{s}]*=[{s}]*"([^"]*)"', attrs)
    if a is None:
        a = _first(f"{name}[{s}]*=[{s}]*'([^']*)'", attrs)
    if a is None:
        # 压缩过的网页属性值常不带引号：href=#x、src=a.jpg
        a = _first(f"(?:^|[{s}]){name}[{s}]*=[{s}]*([^{s}\"'>]+)", attrs)
    return a


# ---------------------------------------------------------------- HTMLToMarkdown

class HTMLToMarkdown:
    def __init__(self, base: str):
        self.base = base
        self.images: list[str] = []
        self.shapes: dict[int, tuple[float, bool]] = {}    # 序号 → (高宽比, 是不是动图)
        self.out = ""
        self.skip_depth = 0
        self.skip_tag = ""
        self.pre = 0
        self.list_stack: list[str] = []
        self.link_starts: list[tuple[int, str]] = []
        self.quote_starts: list[int] = []
        # 简单表格（格子里只有文字、行内格式）写成 Markdown 表格；别的表格（排版用的）照旧一格一段
        self.simple_tables: set[int] = set()
        self.table_stack: list[bool] = []
        self.cells = 0
        self.header_done = False
        self.pos = 0
        self.code_start = -1

    def _md_table(self) -> bool:
        return bool(self.table_stack) and self.table_stack[-1]

    def _end_row(self) -> None:
        """Markdown 表格的一行收尾（</tr>，或者省略了 </tr> 时下一个 <tr>、</table>）；第一行后面加分隔行。"""
        if self.cells:
            self.out = self.out.rstrip(" ") + " |\n"
            if not self.header_done:
                self.out += "|" + " --- |" * self.cells + "\n"
                self.header_done = True
        self.cells = 0

    def convert(self, html: str) -> str:
        self.simple_tables = simple_tables(html)
        last = 0
        for m in _RE_TAG.finditer(html):
            self._text(html[last:m.start()])
            last = m.end()
            if m.group(2) is None:   # 注释
                continue
            self.pos = m.start()
            self._tag(m.group(2).lower(), bool(m.group(1)), m.group(3))
        self._text(html[last:])
        return tidy(self.out)

    def _text(self, raw: str) -> None:
        if self.skip_depth > 0 or not raw:
            return
        t = decode_entities(raw)
        if self.pre > 0:
            self.out += t
            return
        s = _RE_S.sub(" ", t)
        if self._md_table():
            s = s.replace("|", "\\|")
        if _ends_nl(self.out) or self.out.endswith(" ") or not self.out:
            s = s.lstrip(" ")
        self.out += s

    def _block(self) -> None:
        if not self.out:
            return
        if self._md_table():   # 表格里的段落、换行都并成一个空格：表格一行就是一行
            if not self.out.endswith((" ", "\n")):
                self.out += " "
            return
        self.out = self.out.rstrip(" ")
        if not _ends_nlnl(self.out):
            self.out += "\n" if _ends_nl(self.out) else "\n\n"

    def _tag(self, name: str, closing: bool, attrs: str) -> None:
        if self.skip_depth > 0:
            if name == self.skip_tag:
                self.skip_depth += -1 if closing else 1
            return
        if name in _SKIP_TAGS and not closing and not attrs.endswith("/"):
            self.skip_tag, self.skip_depth = name, 1
            return
        # 公众号里隐藏的元素（比如原文链接的占位）
        if not closing and ("display: none" in attrs or "display:none" in attrs) and (name in _BLOCK_TAGS or name == "span"):
            self.skip_tag, self.skip_depth = name, 1
            return
        # 作者栏（头像、名字、认证）不是正文
        if not closing and name != "img":
            cls = _attr("class", attrs)
            if cls is not None and _RE_AVATAR.search(cls):
                self.skip_tag, self.skip_depth = name, 1
                return
        # 懒加载的图放在 <div data-src="…"> 上，不是 <img>
        if not closing and name != "img":
            ds = _attr("data-src", attrs)
            if ds is not None and ds.startswith("http"):
                cls = _attr("class", attrs)
                if cls is not None and _RE_IMAGE_CLASS.search(cls):
                    self._tag("img", False, attrs)
                    if name in _BLOCK_TAGS:
                        self._block()
                    return
        if name == "table":
            if closing:
                if self._md_table():
                    self._end_row()
                if self.table_stack:
                    self.table_stack.pop()
                self._block()
            else:
                self._block()
                self.table_stack.append(self.pos in self.simple_tables)
                self.cells, self.header_done = 0, False
            return
        if self._md_table():
            if name == "tr":
                self._end_row()
                if not closing and self.out and not _ends_nl(self.out):
                    self.out += "\n"
                return
            if name in ("td", "th"):
                if not closing:
                    self.out = self.out.rstrip(" ") + ("| " if self.cells == 0 else " | ")
                    self.cells += 1
                return
        if name == "br":
            self.out += "\n" if self.pre > 0 else ("  \n" if not self._md_table() else " ")
        elif name == "code":
            if self.pre == 0:   # 行内代码；<pre> 里的 <code> 不加；空的 <code></code> 什么都不留
                if not closing:
                    self.out += "`"
                    self.code_start = len(self.out)
                elif self.code_start == len(self.out):
                    self.out = self.out[:-1]
                    self.code_start = -1
                else:
                    self.out += "`"
                    self.code_start = -1
        elif name == "hr":
            self._block()
            self.out += "---"
            self._block()
        elif name == "img":
            self._img(closing, attrs)
        elif name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._block()
            if not closing:
                self.out += "## " if name <= "h2" else "### "
        elif name in ("strong", "b"):
            self.out += "**"
        elif name == "pre":
            self._block()
            if closing:
                self.pre = max(0, self.pre - 1)
                self.out += "\n```"
                self._block()
            else:
                self.pre += 1
                self.out += "```\n"
        elif name in ("ul", "ol"):
            if closing:
                if self.list_stack:
                    self.list_stack.pop()
            else:
                self.list_stack.append(name)
            self._block()
        elif name == "li":
            if closing:
                return
            if not _ends_nl(self.out) and self.out:
                self.out += "\n"
            self.out += "  " * max(0, len(self.list_stack) - 1) + ("1. " if self.list_stack and self.list_stack[-1] == "ol" else "- ")
        elif name == "blockquote":
            self._block()
            if closing and self.quote_starts and self.quote_starts[-1] <= len(self.out):
                start = _boundary(self.out, self.quote_starts.pop())
                inner = _trim(self.out[start:], _WSNL)
                self.out = self.out[:start] + "\n".join("> " + x for x in _split_lines(inner))
                self._block()
            elif not closing:
                self.quote_starts.append(len(self.out))
            elif closing and self.quote_starts:
                self.quote_starts.pop()    # Swift 的 popLast 先弹出再比大小，弹出的那个丢掉
        elif name == "a":
            if closing and self.link_starts and self.link_starts[-1][0] <= len(self.out):
                start, href = self.link_starts.pop()
                start = _boundary(self.out, start)
                label = _trim(self.out[start:])
                if label in _ANCHOR_GLYPHS and (not href or "#" in href):
                    self.out = self.out[:start]
                elif href and label and "![" not in label and "\n" not in label and label != href:
                    self.out = self.out[:start] + f"[{label}]({href})"
            elif closing and self.link_starts:
                self.link_starts.pop()
            elif not closing:
                raw = decode_entities(_attr("href", attrs) or "")
                u = resolve(raw, self.base) if raw else None
                href = u if u is not None and _scheme(u) in ("http", "https") else (raw if raw.startswith("#") else "")
                self.link_starts.append((len(self.out), href))
        elif name in ("td", "th"):
            if not closing and not _ends_nl(self.out):
                self.out += "\u3000"
        elif name in _BLOCK_TAGS:
            self._block()

    def _img(self, closing: bool, attrs: str) -> None:
        if closing:
            return
        src = _attr("data-src", attrs)
        if src is None:
            src = _attr("src", attrs)
        if src is not None and src.startswith("data:"):
            # 懒加载的占位 src（data:）：真图在 srcset 里，取最大的那一张（同手机 HTMLToMarkdown.bestSrcset）。
            # 没有 src 的 <img> 照旧不收（见用例「图片srcset忽略」）
            src = _best_srcset(_attr("srcset", attrs) or _attr("data-srcset", attrs) or "")
        if src is None or src.startswith("data:"):
            return
        u = resolve(decode_entities(src), self.base)
        if u is None or _scheme(u) not in ("http", "https"):
            return
        # 很小的图（分隔线、图标）不要
        w = _attr("data-w", attrs)
        if w is None:
            w = _attr("width", attrs)
        if w is not None:
            n = _swift_int(w)
            if n is not None and n < 60:
                return
        if len(self.images) >= MAX_IMAGES:
            return
        if u in self.images:
            i = self.images.index(u)
            self._block()
            self.out += f"![](IMG:{i})"
            self._block()
            return
        self.images.append(u)
        dr = _attr("data-ratio", attrs)
        ratio = (_swift_double(dr) if dr is not None else None) or 0.0
        if ratio == 0:
            dw, dh = _attr("data-w", attrs), _attr("data-h", attrs)
            fw = _swift_double(dw) if dw is not None else None
            fh = _swift_double(dh) if dh is not None else None
            if fw is not None and fh is not None and fw > 0:
                ratio = fh / fw
        fmt = _query_item(u, "wx_fmt")
        fmt = (fmt if fmt is not None else _path_extension(u)).lower()
        self.shapes[len(self.images) - 1] = (ratio, fmt == "gif" or _attr("data-type", attrs) == "gif")
        self._block()
        self.out += f"![](IMG:{len(self.images) - 1})"
        self._block()


def _best_srcset(srcset: str) -> "str | None":
    """srcset 里最大的一张（w 或 x 数最大；没写数的算 1，同大取靠前的）。地址里常有逗号（Substack 的 CDN），
    候选之间是「逗号加空白」，所以只在这种逗号处切。没有候选返回 None。"""
    best, best_n = None, 0.0
    text = re.sub(rf"^[{_S}]+|[{_S}]+$", "", decode_entities(srcset))   # str.strip()、split() 会把 \x1c-\x1f 当空白，ICU（手机）不会：用 _S
    for cand in re.split(rf",[{_S}]+", text):
        parts = [x for x in re.split(rf"[{_S}]+", cand) if x]
        if not parts or parts[0].startswith("data:"):
            continue
        n = _swift_double(parts[1][:-1]) if len(parts) > 1 and parts[1][-1:] in ("w", "x") else None
        n = n if n is not None else 1.0
        if best is None or n > best_n:
            best, best_n = parts[0], n
    return best


def tidy(s: str) -> str:
    """收拾一下：去掉空的加粗、行首行尾空白、多余空行。"""
    lines: list[str] = []
    in_code = False
    for raw in _split_lines(s):
        line = raw
        if line.startswith("```"):
            in_code = not in_code
        if not in_code:
            line = pair_bold(line)
            hard = line.endswith("  ")
            line = _trim(line)
            if line in ("**", ">"):
                line = ""
            if hard and line:
                line += "  "
        lines.append(line)
    t = "\n".join(lines)
    # 空的标题行；跨了换行的加粗（「**上半句\n\n下半句**」）接成一行
    t = re.sub(r"(?m)^#{1,6}[ \t]*$", "", t)
    for _ in range(3):
        # 下一行是列表项、标题、引用时不接：「- **A** x\n- **B** y」里 A 的收尾和 B 的开头不是一对
        t = re.sub(r"\*\*([^*\n]+)\n+(?![-*+] |\d{1,3}[.)] |#|>)([^*\n]+)\*\*", lambda m: f"**{m.group(1)} {m.group(2)}**", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return _trim(t, _WSNL) + "\n"


def pair_bold(line: str) -> str:
    """一行里的加粗按顺序两两配对：空的加粗去掉；「** 文字 **」里的空格挪到加粗外面。配不成对的不动。"""
    parts = line.split("**")
    if len(parts) < 3 or len(parts) % 2 != 1:
        return line
    out = parts[0]
    for i in range(1, len(parts), 2):
        inner = parts[i]
        core = _trim(inner)
        if not core:
            out += inner
        else:
            lead = inner[:len(inner) - len(inner.lstrip(" \t"))]
            trail = inner[len(inner.rstrip(" \t")):]
            out += lead + "**" + core + "**" + trail
        out += parts[i + 1]
    return re.sub(rf"(?<=[^{_S}])[ \t]{{2,}}(?=[^{_S}])", " ", out)


# ---------------------------------------------------------------- 找正文、去广告

_RE_TABLE_OPEN = re.compile(rf"<table(?=[{_S}>/])[^>]*>", re.I)
_RE_TABLE_BLOCKY = re.compile(rf"<(?:p|div|ul|ol|li|img|table|pre|h[1-6]|blockquote|figure|section|article)(?=[{_S}>/])", re.I)


def simple_tables(html: str) -> set:
    """简单表格的 <table> 起点：里面没有段落、图片、列表、嵌套表格这类块，只有文字和行内格式（同 Swift HTMLToMarkdown.simpleTables）。"""
    out = set()
    for m in _RE_TABLE_OPEN.finditer(html):
        end = _matching_close(html, "table", m.end())
        if end is not None and not _RE_TABLE_BLOCKY.search(html, m.end(), end):
            out.add(m.start())
    return out


def _matching_close(html: str, tag: str, start: int) -> "int | None":
    depth = 1
    for m in re.finditer(rf"<(/?){tag}(?=[{_S}>/])[^>]*>", html[start:], re.I):
        if m.group(1):
            depth -= 1
        elif not m.group(0).endswith("/>"):
            depth += 1
        if depth == 0:
            return start + m.end()
    return None


def container(html: str) -> "str | None":
    """正文所在的那段 HTML：公众号是 #js_content，别的网站找 <article>、<main>，都没有就整个 <body>。"""
    for p in (r'<div[^>]+id="js_content"[^>]*>', r'<div[^>]+id="img-content"[^>]*>', rf"<article[{_S}>]", rf"<main[{_S}>]", rf"<body[{_S}>]"):
        m = re.search(p, html, re.I)
        if not m:
            continue
        tag = (_first(r"^<([a-zA-Z]+)", m.group(0)) or "div").lower()
        end = _matching_close(html, tag, m.end())
        return html[m.start():end] if end is not None else html[m.start():]
    return None


_PROMO = re.compile("点击上方|点击下方|点击蓝字|蓝字关注|关注我们|关注公众号|加个?关注|扫码|扫描二维码|长按识别|长按二维码|识别二维码|识别图中|设为星标|标星|置顶公众号|点个在看|点亮在看|点赞在看|分享给朋友|商务合作|投稿邮箱|赞赏|加群|进群|添加微信|微信号")
_TAIL = re.compile(rf"^(往期推荐|往期回顾|推荐阅读|相关阅读|热门推荐|精选推荐|END){_EOL}")


def drop_ads(md: str, shapes: dict) -> str:
    """公众号文章里常见的不是正文的图：引导关注的横幅、动图、二维码；文末「往期推荐」一节整个不要。"""
    blocks = md.split("\n\n")

    def image_index(b: str) -> "int | None":
        m = re.search(rf"^!\[\]\(IMG:(\d+)\){_EOL}", _trim(b, _WSNL), re.I)
        return int(m.group(1)) if m and m.group(1).isascii() else None

    def is_promo(b: str) -> bool:
        t = _trim(b.replace("*", ""), _WSNL)
        return bool(t) and len(_graphemes(t)) <= 40 and _PROMO.search(t) is not None

    text_idx = [i for i, b in enumerate(blocks) if image_index(b) is None and _trim(b, _WSNL)]
    first_text = text_idx[0] if text_idx else 0
    last_text = text_idx[-1] if text_idx else len(blocks)
    tail = len(blocks)
    for i, b in enumerate(blocks):
        if _TAIL.search(re.sub(rf"[*#{_S}\-—]", "", b)):
            tail = i
            break
    drop: set[int] = set()
    for i, b in enumerate(blocks):
        n = image_index(b)
        if n is None:
            continue
        ratio, gif = shapes.get(n, (0.0, False))
        edge = i < first_text or i > last_text
        wide = 0 < ratio < (0.45 if edge else 0.3)
        is_gif = gif and (ratio == 0 or ratio < 0.8)
        qr = i > last_text and 0.8 < ratio < 1.25
        near = [j for j in (i - 1, i + 1) if 0 <= j < len(blocks) and image_index(blocks[j]) is None]
        promo_near = [j for j in near if is_promo(blocks[j])]
        if wide or is_gif or qr or promo_near:
            drop.add(i)
            drop.update(promo_near)
    drop.update(range(tail, len(blocks)))
    return "\n\n".join(b for i, b in enumerate(blocks) if i not in drop)


# ---------------------------------------------------------------- ClipTidy

_INVISIBLE = dict.fromkeys(map(ord, "\u2060\u200b\u200c\u200d\ufeff"))
_NOISE = re.compile(rf"^(?:/|[-*+]|\d{{1,3}}[.)]|\d{{1,2}}[{_S}]*/[{_S}]*\d{{1,2}}){_EOL}")
_CIRCLED = re.compile(rf"^[①-⑳][{_S}]*[^{_S}][^{_LT}]{{0,28}}{_EOL}")


def unescape_description(s: str) -> str:
    """公众号小绿书的简介写在脚本里：换行是「\\x0a」，尖括号是「\\x26lt;」，末尾还有一串话题标签的 <a>。还原成普通文字。"""
    if "\\x" not in s and "\\u" not in s and "&lt;" not in s:
        return s

    def esc(m):
        v = int(m.group(1) or m.group(2), 16)
        return "" if 0xD800 <= v <= 0xDFFF else chr(v)
    t = re.sub(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4}))", esc, s)
    t = decode_entities(decode_entities(t))
    t = re.sub(r"<a[^>]*wx_topic_link[^>]*>[^<]*</a>", "", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = "\n".join(_trim(x) for x in t.split("\n"))
    return _trim(re.sub(r"\n{3,}", "\n\n", t), _WSNL)


def _norm(s: str) -> str:
    return re.sub(rf"[{_S}*_“”\"'‘’]", "", s).lower()


def clean(md: str, title: str = "") -> str:
    """抓下来的正文里排版用的噪音：零宽字符撑起的空段、「•」打头的假列表、空列表项、轮播图的「01 / 11」、
    公众号的「01.」章节号、正文开头重复一遍的标题。title 为空时用文中第一行「# 标题」。"""
    if "\\x0a" in md or "\\x26" in md:
        md = unescape_description(md)
    lines = [x.translate(_INVISIBLE) for x in md.split("\n")]
    title = _norm(title)
    if not title:
        h1 = next((x for x in lines if x.startswith("# ")), None)
        if h1 is not None:
            title = _norm(h1[2:])
    in_code = False
    dropped_title = False
    last_text = ""    # 上一个非空行：同一张图紧挨着出现两次（轮播图和正文各一份）只留一张

    def next_index(i: int) -> "int | None":
        return next((j for j in range(i + 1, len(lines)) if _trim(lines[j])), None)

    for i in range(len(lines)):
        try:
            line = lines[i]
            if line.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            line = line.replace("****", "")
            t = _trim(line, _WS)
            # 只剩空白、斜杠的行；空列表项、公众号单独一行的章节号「01.」；轮播图计数「01 / 11」
            if not t or _NOISE.search(t):
                lines[i] = ""
                continue
            # 「① 回复前，先读交接单」这种带圈数字打头的短行是小标题
            if _CIRCLED.search(t) and not t.endswith("。"):
                lines[i] = "### " + t
                continue
            if t.startswith("![") and t == _trim(last_text):
                lines[i] = ""
                continue
            # 「•文字」「● 文字」→ 列表项
            g = _graphemes(t)
            if len(g) > 1 and g[0] in ("•", "●", "▪\ufe0e", "·"):
                line = "- " + _trim("".join(g[1:]))
            # 正文开头又写了一遍标题（中英对照稿紧跟着一行「> ## 译名」，一起去掉）
            if not dropped_title and title and t.startswith("## ") and _norm(t[3:]) == title:
                dropped_title = True
                lines[i] = ""
                j = next_index(i)
                if j is not None and lines[j].startswith("> #"):
                    lines[j] = ""
                continue
            lines[i] = line
        finally:
            if _trim(lines[i]):
                last_text = lines[i]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


# ---------------------------------------------------------------- 对外接口

def convert(html: str, base: str) -> tuple:
    """(markdown, images, shapes)：图片先写成 ![](IMG:序号)，地址收在 images（按序号）里；
    shapes：序号 → (高宽比, 是不是动图)，认广告图用。"""
    conv = HTMLToMarkdown(base)
    md = conv.convert(html)
    return md, conv.images, conv.shapes


def to_article(html: str, base: str, title: str = "", whole: bool = False) -> dict:
    """整页 HTML → {"markdown": 图片引用已是 ![](attachments/<16hex>.<扩展名>) 的正文, "images": {本地文件名: 原图地址}}。
    照手机 Clipper.fetch 的普通文章那一支：找正文容器 → 转换 → 去广告 → ClipTidy.clean → 同一张图的几个地址换成最好的那个，
    正文里 IMG:序号 换成本地名。纯图片的文章（正文不到 50 个字）那一支（imagePost）这里没做。
    whole：html 已经是挑好的正文（订阅源里的全文、电脑抓文章页时 core/sources 挑出的容器），不再找容器，整段转换。"""
    c = html if whole else container(html)
    md, images, shapes = convert(c, base) if c is not None else ("", [], {})
    out = clean(drop_ads(md, shapes), title)
    best = clips.unique_image_urls(images)
    best_of = {clips.image_key(u): u for u in best}
    best = [best_of.get(clips.image_key(u), u) for u in images]
    result: dict[str, str] = {}
    for i, u in enumerate(best):
        if f"](IMG:{i})" in out:
            result[clips.local_name(u)] = u
    for i, u in enumerate(best):
        out = out.replace(f"](IMG:{i})", f"]({clips.local_name(u)})")
    # 上面已经按 image_key 换成最好的版本，这一步照任务要求再过一遍 merge_variants（此时不会再改东西）
    out, result = clips.merge_variants(out, result)
    return {"markdown": out, "images": result}
