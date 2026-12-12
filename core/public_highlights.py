"""把本地文件里的划线（==文字==）整理成上行用的 [{quote, before}]（M8）。

服务器按「骨架文本」定位（docs/云端规格/v0.7-社交与数据主权.md 3.3）：NFC，去掉不渲染的东西，再 NFKC、转小写、只留字母数字。
quote 是划的字（去掉链接地址等标记），before 是它前面的原文转成骨架后的最后 40 个字符。
本文件里的 strip、fold 是 cloud/public/skeleton.py 的拷贝（core 不能导入 cloud，边界测试会查）；
tests/test_public_link_highlights.py 逐例对表，两边一改就变红。

重点：before 必须先去掉文件里的 ==、批注号 [^note-N]，否则服务器把「note3」当成前文，重复句就对不上。
"""
from __future__ import annotations

import html
import hashlib
import json
import re
import unicodedata

from core import annotations

MIN_LEN = 2                 # 骨架少于 2 个字不能划线（服务器同）
MAX_QUOTE = 500             # 服务器：划线最多 500 字
BEFORE_KEEP = 40            # 服务器：前文最多 40 个字
MAX_PER_DOC = 200           # 服务器：一篇最多 200 条

_FENCE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.M)
_IMAGE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)|!\[\[[^\]\n]*\]\]")
_REF_DEF = re.compile(r"^ {0,3}\[[^\]\n]+\]:[ \t]*\S.*$", re.M)
_FOOT_MARK = re.compile(r"\[\^[^\]\n]+\]")
_WIKI = re.compile(r"\[\[(?:([^\]|\n]*)\|)?([^\]\n]*)\]\]")
_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\n]*)\)")
_REF_LINK = re.compile(r"\[([^\]\n]+)\](\[[^\]\n]*\])")
_CALLOUT = re.compile(r"^[ \t]*>[ \t>]*(\[![A-Za-z-]+\][+-]?)", re.M)
_TAG = re.compile(r"</?[A-Za-z][^>\n]*>|<!--.*?-->", re.S)
_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_LIST_NUM = re.compile(r"^[ \t]*(\d+[.)])[ \t]+", re.M)


def strip(md: str) -> str:
    """去掉不渲染的东西，返回去标记后的正文（同 cloud/public/skeleton.strip）。"""
    src = unicodedata.normalize("NFC", md)
    n = len(src)
    dead = bytearray(n)
    repl: dict[int, str] = {}

    def kill(a: int, b: int) -> None:
        for i in range(a, b):
            dead[i] = 1

    if src.startswith("---"):
        m = re.match(r"---[ \t]*\n.*?\n---[ \t]*(?:\n|$)", src, re.S)
        if m:
            kill(0, m.end())
    for m in _FENCE.finditer(src):
        kill(m.start(), m.end())
    for m in _IMAGE.finditer(src):
        kill(m.start(), m.end())
    for m in _REF_DEF.finditer(src):
        kill(m.start(), m.end())
    for m in _FOOT_MARK.finditer(src):
        kill(m.start(), m.end())
    for m in _WIKI.finditer(src):
        kill(m.start(), m.start() + 2)
        kill(m.end() - 2, m.end())
        if m.group(1) is not None:
            kill(m.start() + 2, m.start(2))
    for m in _LINK.finditer(src):
        kill(m.start(), m.start() + 1)
        kill(m.start(2) - 2, m.end())
    for m in _REF_LINK.finditer(src):
        kill(m.start(), m.start() + 1)
        kill(m.start(2) - 1, m.end())
    for m in _CALLOUT.finditer(src):
        kill(m.start(1), m.end(1))
    for m in _TAG.finditer(src):
        kill(m.start(), m.end())
    for m in _LIST_NUM.finditer(src):
        kill(m.start(1), m.end(1))
    for m in _ENTITY.finditer(src):
        ch = html.unescape(m.group(0))
        if len(ch) == 1 and ch != m.group(0):
            repl[m.start()] = ch
            kill(m.start() + 1, m.end())
        else:
            kill(m.start(), m.end())
    return "".join(repl.get(i, src[i]) for i in range(n) if not dead[i])


def fold(text: str) -> str:
    """NFC、NFKC、转小写、只留字母数字（同 cloud/public/skeleton.fold）。"""
    out = []
    for ch in unicodedata.normalize("NFC", text or ""):
        for c in unicodedata.normalize("NFKC", ch).lower():
            if unicodedata.category(c)[0] in ("L", "N"):
                out.append(c)
    return "".join(out)


def skeleton(md: str) -> str:
    return fold(strip(md))


def highlights_of(text: str) -> list[dict]:
    """文件里的划线，按出现顺序：[{"quote": 划的字, "before": 前文骨架最后 40 个字符}]。
    代码块里的 == 不算。划的字太短（骨架不足 2 个字）或太长（超过 500 字）的不要：服务器也会跳过它们。
    超过 200 条只取前 200 条。"""
    if not text or "==" not in text:
        return []
    masked = annotations.mask_code(text)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for m in annotations.MARK_RE.finditer(masked):
        raw = text[m.start(1):m.end(1)]
        quote = " ".join(strip(raw).split())
        if len(fold(quote)) < MIN_LEN or len(quote) > MAX_QUOTE:
            continue
        # 前文：本条划线之前的原文，去掉所有划线记号和批注号（云端正文里没有它们）
        head = annotations.MARK_RE.sub(lambda mm: mm.group(1), text[:m.start()])
        before = skeleton(head)[-BEFORE_KEEP:]
        key = (fold(quote), before)
        if key in seen:
            continue
        seen.add(key)
        out.append({"quote": quote, "before": before})
        if len(out) >= MAX_PER_DOC:
            break
    return out


def fingerprint(cloud_sha: str, items: list[dict]) -> str:
    """划线集合 + 云端正文版本的指纹：任何一边变了都会变。"""
    blob = json.dumps([cloud_sha, [[i["quote"], i["before"]] for i in items]], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
