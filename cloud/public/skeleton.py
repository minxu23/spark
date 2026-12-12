"""公共文章的「骨架文本」：划线、批注定位和「N 人划过」用同一个对齐办法（docs/云端规格/v0.7-社交与数据主权.md 3.3 节）。

客户端拿到的是渲染后的字，服务器存的是 Markdown。两边都转成骨架文本再比：
先 NFC；去掉不会渲染成正文的东西（文件头、图片、链接地址、脚注、围栏线等）；再逐字 NFKC、转小写，只留字母和数字。
标点、空白、加粗、链接地址的差别就都不影响对齐。

骨架文本带着「每个字在去标记后的正文里的位置」，所以可以从骨架下标切回读得懂的原文片段。
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass

MIN_LEN = 2                # 骨架少于 2 个字，不能划线
MAX_SNIPPET = 200          # 区间原文片段最长多少字

_FENCE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.M)
_IMAGE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)|!\[\[[^\]\n]*\]\]")
_REF_DEF = re.compile(r"^ {0,3}\[[^\]\n]+\]:[ \t]*\S.*$", re.M)          # 含脚注定义 [^1]: …
_FOOT_MARK = re.compile(r"\[\^[^\]\n]+\]")
_WIKI = re.compile(r"\[\[(?:([^\]|\n]*)\|)?([^\]\n]*)\]\]")
_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\n]*)\)")
_REF_LINK = re.compile(r"\[([^\]\n]+)\](\[[^\]\n]*\])")
_CALLOUT = re.compile(r"^[ \t]*>[ \t>]*(\[![A-Za-z-]+\][+-]?)", re.M)
_TAG = re.compile(r"</?[A-Za-z][^>\n]*>|<!--.*?-->", re.S)
_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_LIST_NUM = re.compile(r"^[ \t]*(\d+[.)])[ \t]+", re.M)


class Skeleton:
    """text：骨架文本。plain：去标记后的正文。pos[i]：骨架第 i 个字在 plain 里的位置。"""

    __slots__ = ("text", "plain", "pos")

    def __init__(self, text: str, plain: str, pos: list[int]):
        self.text, self.plain, self.pos = text, plain, pos

    def snippet(self, start: int, end: int) -> str:
        """骨架 [start, end) 对应的、读得懂的原文片段（带标点和空白），最多 MAX_SNIPPET 字。"""
        if not self.pos or start >= end:
            return ""
        a = self.pos[max(0, start)]
        b = self.pos[min(end, len(self.pos)) - 1] + 1
        out = " ".join(self.plain[a:b].split())
        return out[:MAX_SNIPPET]


def _kill(dead: bytearray, a: int, b: int) -> None:
    for i in range(a, b):
        dead[i] = 1


def strip(md: str) -> tuple[str, list[int]]:
    """去掉不渲染的东西。返回 (去标记后的字符串, 每个字在 NFC 后原文里的下标)。"""
    src = unicodedata.normalize("NFC", md)
    n = len(src)
    dead = bytearray(n)
    repl: dict[int, str] = {}
    if src.startswith("---"):
        m = re.match(r"---[ \t]*\n.*?\n---[ \t]*(?:\n|$)", src, re.S)
        if m:
            _kill(dead, 0, m.end())
    for m in _FENCE.finditer(src):
        _kill(dead, m.start(), m.end())
    for m in _IMAGE.finditer(src):
        _kill(dead, m.start(), m.end())
    for m in _REF_DEF.finditer(src):
        _kill(dead, m.start(), m.end())
    for m in _FOOT_MARK.finditer(src):
        _kill(dead, m.start(), m.end())
    for m in _WIKI.finditer(src):
        # [[目标|别名]] 留别名；[[目标]] 留目标
        _kill(dead, m.start(), m.start() + 2)
        _kill(dead, m.end() - 2, m.end())
        if m.group(1) is not None:
            _kill(dead, m.start() + 2, m.start(2))
    for m in _LINK.finditer(src):
        _kill(dead, m.start(), m.start() + 1)
        _kill(dead, m.start(2) - 2, m.end())
    for m in _REF_LINK.finditer(src):
        _kill(dead, m.start(), m.start() + 1)
        _kill(dead, m.start(2) - 1, m.end())
    for m in _CALLOUT.finditer(src):
        _kill(dead, m.start(1), m.end(1))
    for m in _TAG.finditer(src):
        _kill(dead, m.start(), m.end())
    for m in _LIST_NUM.finditer(src):
        _kill(dead, m.start(1), m.end(1))
    for m in _ENTITY.finditer(src):
        ch = html.unescape(m.group(0))
        if len(ch) == 1 and ch != m.group(0):
            repl[m.start()] = ch
            _kill(dead, m.start() + 1, m.end())
        else:
            _kill(dead, m.start(), m.end())
    chars: list[str] = []
    where: list[int] = []
    for i in range(n):
        if dead[i]:
            continue
        chars.append(repl.get(i, src[i]))
        where.append(i)
    return "".join(chars), where


def build(md: str) -> Skeleton:
    plain, _ = strip(md)
    out: list[str] = []
    pos: list[int] = []
    for i, ch in enumerate(plain):
        for c in unicodedata.normalize("NFKC", ch).lower():
            if unicodedata.category(c)[0] in ("L", "N"):
                out.append(c)
                pos.append(i)
    return Skeleton("".join(out), plain, pos)


def fold(text: str) -> str:
    """选中的文字、前文，按同样的办法转成骨架（不去 Markdown：渲染后的字里没有标记）。"""
    out = []
    for ch in unicodedata.normalize("NFC", text or ""):
        for c in unicodedata.normalize("NFKC", ch).lower():
            if unicodedata.category(c)[0] in ("L", "N"):
                out.append(c)
    return "".join(out)


class NotFound(ValueError):
    pass


class Ambiguous(ValueError):
    pass


class TooShort(ValueError):
    pass


def locate(skel: str, quote: str, before: str = "") -> tuple[int, int]:
    """选中文字在骨架里的位置 (start, end)。找不到 NotFound；太短 TooShort；有多处又分不出 Ambiguous。"""
    needle = fold(quote)
    if len(needle) < MIN_LEN:
        raise TooShort()
    hits = _all(skel, needle)
    if not hits:
        raise NotFound()
    if len(hits) == 1:
        return hits[0], hits[0] + len(needle)
    ctx = fold(before)
    if ctx:
        good = [h for h in hits if skel[max(0, h - len(ctx)):h] == ctx or (0 < h < len(ctx) and ctx.endswith(skel[:h]))]
        if len(good) == 1:
            return good[0], good[0] + len(needle)
    raise Ambiguous()


def relocate(skel: str, quote: str, before: str, old_start: int) -> tuple[int, int] | None:
    """文章更新以后重新找：先看原位置还在不在，再按前文找；找不到返回 None。"""
    needle = fold(quote)
    if len(needle) < MIN_LEN:
        return None
    if skel[old_start:old_start + len(needle)] == needle:
        return old_start, old_start + len(needle)
    try:
        return locate(skel, quote, before)
    except (NotFound, Ambiguous, TooShort):
        return None


def _all(hay: str, needle: str) -> list[int]:
    out, i = [], hay.find(needle)
    while i != -1:
        out.append(i)
        i = hay.find(needle, i + 1)
    return out


@dataclass(frozen=True)
class Range:
    start: int
    end: int
    account: str
