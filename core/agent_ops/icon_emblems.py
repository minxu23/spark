"""来源图标的文字设计：不放图形，只留名字里的区分词（保持原来的大小写，一词一行，最多三行）和年份。

- 同一主办方（All-In、OCP……）共用一个色相，一眼是一家人；区分词不同，区分得开。
- 全部用矩形、多边形和字画，PNG 和 SVG 用同一份描述。
- 字用 Helvetica，汉字名再试苹方等汉字字体。
"""
from __future__ import annotations

import colorsys
import hashlib
import math
import re
import unicodedata

SIZE = 256
WHITE = (255, 255, 255)

# 区分词里不算数的词；全拉丁名字才用它们筛
_FILLER = {"summit", "symposium", "conference", "main", "stage", "track", "future", "technologies", "technology",
           "now", "and", "the", "of", "for", "in", "your", "our", "to", "a", "school", "annual", "keynote", "series", "show", "podcast"}
_FAMILY_SKIP = _FILLER | {"ai", "global", "apac", "emea", "us", "world"}


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def words(folder: str) -> list:
    """拉丁词（连字符连着的算一个），年份不要。"""
    return [w for w in re.findall(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*", folder)]


def cjk(folder: str) -> str:
    return "".join(re.findall(r"[一-鿿]+", folder))


def label_words(folder: str) -> list:
    """图标下面的区分词（保持原来的大小写），最多三行。
    一个词一行；词多于三个，多出来的并进最后一行（Life Sciences）。只剩一个词的 Summit 之类补回来。
    汉字开头的名字：汉字名一行，后面接最多两个拉丁区分词。"""
    ws = words(folder)
    keep = [w for w in ws if w.lower() not in _FILLER]
    zh = cjk(folder)
    if zh and folder.strip()[:1] in zh:
        keep = [zh[:4]] + keep[:2]
    elif len(keep) < 2 and len(ws) > len(keep):
        extra = [w for w in ws if w.lower() in ("summit", "symposium", "conference")]
        keep = keep + extra[:1]
    if not keep and zh:
        keep = [zh[:4]]
    if len(keep) > 3:
        keep = keep[:2] + [" ".join(keep[2:])]
    return keep


def year_of(folder: str) -> str:
    m = re.search(r"(?<!\d)(20\d\d)(?!\d)", folder)
    return m.group(1) if m else ""


def family(folder: str) -> str:
    """主办方：第一个不算虚词的词（AI 只在没有别的词时才用）。"""
    zh = cjk(folder)
    ws = words(folder)
    for w in ws:
        if w.lower() not in _FAMILY_SKIP:
            return w.lower()
    if zh:
        return zh
    return ws[0].lower() if ws else _nfc(folder).lower()


def _hue(fam: str) -> float:
    h = int.from_bytes(hashlib.sha256(fam.encode("utf-8")).digest()[:4], "big")
    return (h % 360) / 360.0


def _rgb(h: float, s: float, l: float) -> tuple:
    r, g, b = colorsys.hls_to_rgb(h % 1.0, l, s)
    return (int(r * 255), int(g * 255), int(b * 255))


# ------------------------------------------------------------------ 三个候选

def design(k: int, folder: str, fit) -> dict:
    """fit(text, size, max_w) → 能放下的字号。三个候选：色底、深色底、两色斜分；字都占满整个图标。"""
    h = _hue(family(folder))
    lines = label_words(folder)
    year = year_of(folder)
    clip = ("rrect", (14, 14, 242, 242, 58))
    if k == 0:       # 色底，底部一条深色带放年份的颜色感
        base = _rgb(h, .58, .42)
        items = [("rect", (0, 0, SIZE, SIZE), base)]
    elif k == 1:     # 深色底，一条亮色横线
        base = _rgb(h, .35, .13)
        items = [("rect", (0, 0, SIZE, SIZE), base), ("rect", (40, 206, 216, 211), _rgb(h, .85, .66))]
    else:            # 两色斜分
        base, other = _rgb(h, .6, .45), _rgb((h + .08) % 1.0, .6, .3)
        items = [("rect", (0, 0, SIZE, SIZE), base), ("poly", [(256, 0), (256, 256), (0, 256)], other)]
    items += _label_items(lines, year, 34, 222 if k != 1 else 200, fit, left=28)
    return {"clip": clip, "items": items}


def _label_items(lines: list, year: str, top: int, bot: int, fit, left: int = 28) -> list:
    """一到三行字，居中，保持原来的大小写；年份放最后一行，小一点、淡一点。字尽量大。"""
    rows = [(w, 1.0) for w in lines] + ([(year, .72)] if year else [])
    if not rows:
        return []
    n = len(rows)
    gap = 6
    avail = bot - top
    cap = min(72, (avail - gap * (n - 1)) // n + (8 if n <= 2 else 0))
    max_w = 256 - 2 * max(left, 28) - 14
    sizes = [fit(w, cap, max_w) for w, a in rows if a == 1.0]
    if year:       # 年份比最小的词还小一档
        sizes.append(min(fit(year, max(22, int(cap * .62)), max_w), max(18, int(min(sizes) * .75)) if sizes else 99))
    total = sum(sizes) + gap * (n - 1)
    y = top + (avail - total) // 2
    cx = 128 + (left - 28) // 2
    out = []
    for (w, a), sz in zip(rows, sizes):
        out.append(("text", (cx, y + sz // 2, w, sz), WHITE + (int(255 * a),)))
        y += sz + gap
    return out
