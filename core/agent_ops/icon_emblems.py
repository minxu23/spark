"""来源图标的海报式设计：每个来源一个能认出来的图形（徽记）加下面的区分词。

做法：
- 徽记按名字里的词挑（Davos→山峰、Liquidity→水滴、OCP→服务器、Agentic→节点网络……），挑不出来的按名字定一个。
- 同一主办方（All-In、OCP……）共用一个色相，一眼是一家人；徽记和区分词不同，区分得开。
- 全部用矩形、圆、多边形画，PNG 和 SVG 用同一份描述；不画真实品牌的标志。
- 色相从主办方名取，不依赖色板；字用 Helvetica，汉字名再试苹方等汉字字体。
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


# ------------------------------------------------------------------ 徽记
# 在 100×100 的格子里画，按 (cx, cy, k) 搬到图上。fg 是亮色，bg 是底色，ac 是强调色。

def _line(x0, y0, x1, y1, w):
    dx, dy = x1 - x0, y1 - y0
    n = math.hypot(dx, dy) or 1.0
    ox, oy = -dy / n * w / 2, dx / n * w / 2
    return [(x0 + ox, y0 + oy), (x1 + ox, y1 + oy), (x1 - ox, y1 - oy), (x0 - ox, y0 - oy)]


def _peaks(fg, bg, ac):
    return [("circle", (72, 26, 12), ac), ("poly", [(2, 90), (42, 22), (82, 90)], fg),
            ("poly", [(40, 90), (70, 46), (100, 90)], ac), ("poly", [(42, 22), (33, 40), (42, 36), (51, 42)], bg)]


def _chip(fg, bg, ac):
    items = [("circle", (50, 50, 46), fg)]
    for i in range(8):
        a = i * math.pi / 4
        c, s = math.cos(a), math.sin(a)
        items.append(("poly", _line(50 + c * 36, 50 + s * 36, 50 + c * 46, 50 + s * 46, 9), bg))
    items += [("circle", (50, 50, 30), bg), ("circle", (50, 50, 24), ac),
              ("poly", [(50, 36), (62, 50), (50, 64), (38, 50)], bg)]
    return items


def _drop(fg, bg, ac):
    return [("poly", [(50, 4), (22, 50), (78, 50)], fg), ("circle", (50, 62, 30), fg),
            ("circle", (40, 62, 7), ac), ("rect", (14, 92, 86, 97), ac)]


def _stack(fg, bg, ac):
    items = []
    for i, y in enumerate((8, 36, 64)):
        items.append(("rrect", (6, y, 94, y + 24, 6), fg if i != 1 else ac))
        items += [("circle", (20, y + 12, 4), bg), ("circle", (32, y + 12, 4), bg),
                  ("rect", (50, y + 9, 84, y + 15), bg)]
    return items


def _globe(fg, bg, ac):
    return [("circle", (50, 50, 46), fg), ("circle", (50, 50, 39), bg), ("rect", (48, 8, 52, 92), fg),
            ("rect", (8, 48, 92, 52), fg), ("circle", (50, 50, 24), fg), ("circle", (50, 50, 19), bg),
            ("circle", (50, 50, 9), ac)]


def _nodes(fg, bg, ac):
    pts = [(16, 20), (86, 24), (18, 82), (84, 78)]
    items = [("poly", _line(50, 50, x, y, 5), fg) for x, y in pts]
    items += [("poly", _line(16, 20, 86, 24, 3), fg), ("poly", _line(18, 82, 84, 78, 3), fg)]
    items += [("circle", (x, y, 11), fg) for x, y in pts]
    items += [("circle", (50, 50, 17), ac), ("circle", (50, 50, 7), bg)]
    return items


def _steps(fg, bg, ac):
    items = [("rect", (6, 66, 26, 94), fg), ("rect", (30, 48, 50, 94), fg), ("rect", (54, 30, 74, 94), fg),
             ("rect", (78, 8, 98, 94), ac)]
    return items


def _cross(fg, bg, ac):
    return [("circle", (50, 50, 46), tuple(fg[:3]) + (60,)), ("rrect", (38, 12, 62, 88, 6), fg),
            ("rrect", (12, 38, 88, 62, 6), fg), ("circle", (50, 50, 9), ac)]


def _tree(fg, bg, ac):
    return [("poly", [(50, 2), (24, 38), (76, 38)], fg), ("poly", [(50, 24), (16, 62), (84, 62)], fg),
            ("poly", [(50, 46), (8, 88), (92, 88)], ac), ("rect", (44, 86, 56, 98), fg)]


def _chevrons(fg, bg, ac):
    items = []
    for i, dy in enumerate((0, 26, 52)):
        col = ac if i == 0 else fg
        items.append(("poly", [(8, 38 + dy), (50, 2 + dy), (92, 38 + dy), (92, 54 + dy), (50, 18 + dy), (8, 54 + dy)], col))
    return items


def _cloud(fg, bg, ac):
    return [("circle", (28, 62, 18), fg), ("circle", (48, 40, 24), fg), ("circle", (72, 48, 22), fg),
            ("circle", (86, 66, 14), fg), ("rrect", (14, 58, 94, 82, 12), fg), ("circle", (48, 40, 10), ac),
            ("rect", (22, 90, 78, 95), ac)]


def _wind(fg, bg, ac):
    return [("rrect", (6, 14, 72, 28, 7), fg), ("rrect", (24, 36, 94, 50, 7), ac),
            ("rrect", (4, 58, 60, 72, 7), fg), ("rrect", (30, 80, 88, 94, 7), fg)]


def _star(fg, bg, ac):
    return [("poly", [(50, 2), (60, 40), (98, 50), (60, 60), (50, 98), (40, 60), (2, 50), (40, 40)], fg),
            ("circle", (50, 50, 14), ac), ("circle", (50, 50, 6), bg)]


def _lens(fg, bg, ac):
    return [("circle", (50, 50, 46), fg), ("circle", (50, 50, 33), bg), ("circle", (50, 50, 21), ac),
            ("circle", (50, 50, 9), bg), ("circle", (60, 40, 5), fg)]


EMBLEMS = {"peaks": _peaks, "chip": _chip, "drop": _drop, "stack": _stack, "globe": _globe, "nodes": _nodes,
           "steps": _steps, "cross": _cross, "tree": _tree, "chevrons": _chevrons, "cloud": _cloud,
           "wind": _wind, "star": _star, "lens": _lens}

# 名字里有这些词就用对应的徽记，从上往下找；找不到按名字定一个
_RULES = (("liquidity", "drop"), ("davos", "peaks"), ("global", "globe"), ("apac", "stack"), ("infra", "stack"),
          ("ocp", "stack"), ("agentic", "nodes"), ("ascent", "steps"), ("vision", "lens"), ("health", "cross"),
          ("oracle", "cross"), ("红杉", "tree"), ("sequoia", "tree"), ("startup", "chevrons"),
          ("dreamforce", "cloud"), ("mistral", "wind"), ("frontier", "star"), ("pioneer", "star"),
          ("all-in", "chip"))


def pick_emblem(folder: str) -> str:
    low = _nfc(folder).lower()
    for key, name in _RULES:
        if key in low:
            return name
    names = sorted(EMBLEMS)
    return names[int.from_bytes(hashlib.sha256(low.encode("utf-8")).digest()[:4], "big") % len(names)]


def _emblem_items(name: str, cx: float, cy: float, k: float, fg, bg, ac) -> list:
    """把 100×100 的徽记搬到 (cx, cy)，放大 k 倍。"""
    def X(x): return round(cx + (x - 50) * k)
    def Y(y): return round(cy + (y - 50) * k)
    out = []
    for sh in EMBLEMS[name](fg, bg, ac):
        kind, geom, fill = sh
        if kind == "circle":
            x, y, r = geom
            out.append(("circle", (X(x), Y(y), round(r * k)), fill))
        elif kind == "rect":
            x0, y0, x1, y1 = geom
            out.append(("rect", (X(x0), Y(y0), X(x1), Y(y1)), fill))
        elif kind == "rrect":
            x0, y0, x1, y1, r = geom
            out.append(("rrect", (X(x0), Y(y0), X(x1), Y(y1), round(r * k)), fill))
        else:
            out.append(("poly", [(X(x), Y(y)) for x, y in geom], fill))
    return out


# ------------------------------------------------------------------ 三个候选

def design(k: int, folder: str, fit) -> dict:
    """fit(text, size, max_w) → 能放下的字号。"""
    fam = family(folder)
    h = _hue(fam)
    emb = pick_emblem(folder)
    lines = label_words(folder)
    year = year_of(folder)
    clip = ("rrect", (14, 14, 242, 242, 58))
    if k == 0:       # 色底，徽记在上，字在下面的深色带里
        base, band = _rgb(h, .58, .42), _rgb(h, .62, .27)
        items = [("rect", (0, 0, SIZE, SIZE), base), ("rect", (0, 138, SIZE, SIZE), band)]
        items += _emblem_items(emb, 128, 76, 1.0, WHITE + (245,), base, _rgb(h, .9, .8))
        text_top, text_bot = 142, 238
    elif k == 1:     # 深色底，徽记用亮色
        base = _rgb(h, .35, .13)
        items = [("rect", (0, 0, SIZE, SIZE), base), ("circle", (128, 74, 92), _rgb(h, .6, .2))]
        items += _emblem_items(emb, 128, 76, 1.0, _rgb(h, .85, .66) + (255,), base, _rgb(h, .9, .86))
        text_top, text_bot = 142, 238
    else:            # 两色斜分，徽记大一些
        base, other = _rgb(h, .6, .45), _rgb((h + .08) % 1.0, .6, .3)
        items = [("rect", (0, 0, SIZE, SIZE), base), ("poly", [(256, 0), (256, 256), (0, 256)], other)]
        items += _emblem_items(emb, 128, 80, 1.12, WHITE + (240,), other, _rgb((h + .08) % 1.0, .85, .82))
        text_top, text_bot = 148, 240
    items += _label_items(lines, year, text_top, text_bot, fit)
    return {"clip": clip, "items": items}


def _label_items(lines: list, year: str, top: int, bot: int, fit) -> list:
    """两到三行字，居中，保持原来的大小写；年份放最后一行，小一点、淡一点。"""
    rows = [(w, 1.0) for w in lines] + ([(year, .72)] if year else [])
    if not rows:
        return []
    n = len(rows)
    gap = 3
    avail = bot - top
    cap = min(40, (avail - gap * (n - 1)) // n)
    sizes = []
    for w, a in rows:
        c = cap if a == 1.0 else max(18, int(cap * .7))
        sizes.append(fit(w, c, 184))
    total = sum(sizes) + gap * (n - 1)
    y = top + (avail - total) // 2
    out = []
    for (w, a), sz in zip(rows, sizes):
        out.append(("text", (128, y + sz // 2, w, sz), WHITE + (int(255 * a),)))
        y += sz + gap
    return out
