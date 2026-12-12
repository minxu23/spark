"""来源图标：三个确定的候选（Pillow 画 PNG，同一份描述出 SVG 存档）和 set_icon、clear_icon 两个操作。规格 §6.4。"""
from __future__ import annotations

import base64
import hashlib
import io
import re
import unicodedata
from typing import Optional

from core import source_icons, vault
from core.agent_ops import base, icon_palette
from core.agent_ops.base import OpError, Operation

SIZE = 256
NO_PILLOW = "这台电脑没装 Pillow，不能生成图标"
IDS = ("c1", "c2", "c3")
_FONTS = ("/System/Library/Fonts/Helvetica.ttc", "Arial.ttf", "/Library/Fonts/Arial.ttf")


class IconError(OpError):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise IconError(NO_PILLOW, 503) from None
    return Image, ImageDraw, ImageFont


def pillow_ok() -> bool:
    try:
        _pil()
        return True
    except IconError:
        return False


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _seed(rel: str) -> int:
    return int.from_bytes(hashlib.sha256(_nfc(rel).encode("utf-8")).digest()[:8], "big")


def _letter(folder: str) -> str:
    """图标上的字：先找全大写的缩写（OCP、AI、YC，2 到 4 个字母），没有就取第一个拉丁字母。
    只用拉丁字母：服务端字体不一定带中文字形；中文名没有拉丁字母时图标上不放字。"""
    m = re.search(r"(?<![A-Za-z])[A-Z]{2,4}(?![A-Za-z])", folder)
    if m:
        return m.group(0)
    m = re.search(r"[A-Za-z]", folder)
    return m.group(0).upper() if m else ""


# 名字里太常见、区分不了来源的词：不拿来当图标上的字
_GENERIC = {"ai", "summit", "symposium", "conference", "global", "world", "track", "stage", "main", "vision",
            "future", "technologies", "technology", "the", "and", "of", "for", "in", "now", "annual", "keynote",
            "podcast", "show", "blog", "news", "weekly", "daily", "apac", "emea", "us", "tech", "talks", "talk"}


def _words(folder: str) -> list:
    """名字里的拉丁词（去掉年份、连字符连着的算一个词）。"""
    return [w for w in re.findall(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*", folder)]


def _key_word(folder: str) -> str:
    """最能区分这个来源的词：没被 _GENERIC 收的词里最长的一个（一样长取靠前的）；都收了就取第一个词。"""
    ws = _words(folder)
    keys = [w for w in ws if w.lower() not in _GENERIC]
    if keys:
        return max(keys, key=len)
    return ws[0] if ws else ""


def _letters(folder: str) -> tuple:
    """三个候选各用不一样的字，免得一批来源的图标都是同一个「AI」：
    c1 取各个词的首字母（最多 3 个，AI 也算一个词：Agentic AI Summit → AAS，AI Ascent → AA）；
    c2 取最能区分的那个词的前两个字母（Davos → Da）；
    c3 取名字里的全大写缩写（OCP、YC），缩写是 AI 这类太常见的就取区分词的第一个字母。"""
    ws = [w for w in _words(folder) if not w.isdigit()]
    initials = "".join(w[0].upper() for w in ws if w.lower() not in ("and", "the", "of", "for"))[:3]
    key = _key_word(folder)
    two = key[:2].upper()
    abbr = _letter(folder)
    third = abbr if abbr.lower() not in _GENERIC and len(abbr) >= 2 else (key[:1].upper() if key else "")
    return initials, two, third


def _font(ImageFont, size: int = 120):
    for name in _FONTS:
        for idx in (1, 0):   # Helvetica.ttc 的第 1 个是粗体
            try:
                return ImageFont.truetype(name, size, index=idx)
            except (OSError, ValueError):
                continue
    try:
        return ImageFont.load_default(size=max(size - 20, 8))
    except Exception:  # noqa: BLE001
        return None


def _fit(ImageFont, text: str, size: int, max_w: int) -> int:
    """字号从 size 往下减，直到这串字不超过 max_w 宽。"""
    while size > 12:
        f = _font(ImageFont, size)
        if f is None or not hasattr(f, "getlength") or f.getlength(text) <= max_w:
            return size
        size -= 4
    return size


WHITE = (255, 255, 255)


def _t(text: str, x: int, y: int, size: int, alpha: float = 1.0) -> tuple:
    return ("text", (x, y, text, size), WHITE + (int(255 * alpha),))


def _mix(c1: tuple, c2: tuple, t: float) -> tuple:
    return tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


def _design(k: int, rel: str, folder: str, color: tuple, color2: tuple, seed: int) -> dict:
    """一个候选的描述：{"clip": 外形, "items": [图形和字]}。
    c1 名牌：圆角方块，斜纹底，上面各词首字母，下面区分词；c2 圆：同心圆，中间区分词前两个字母；
    c3 纯图形：没有字，按来源名排出一组图形（同一个来源永远一样，不同来源的组合不一样）。"""
    _, _, ImageFont = _pil()
    initials, two, third = _letters(folder)
    key = _key_word(folder).upper()[:14]
    dark = _mix(color, (0, 0, 0), 0.25)
    if k == 0:
        items = [("rrect", (0, 0, SIZE, SIZE, 0), color)]
        for i, off in enumerate((-40, 40, 120)):    # 斜纹
            w = 34
            items.append(("poly", [(off, 0), (off + w, 0), (off + w + SIZE, SIZE), (off + SIZE, SIZE)],
                          WHITE + (26,)))
        if initials:
            sz = _fit(ImageFont, initials, 104, 190)
            items.append(_t(initials, 128, 108 if key else 128, sz))
        if key and key.title() != initials:
            items.append(("rect", (84, 168, 172, 171), WHITE + (150,)))
            items.append(_t(key, 128, 200, _fit(ImageFont, key, 38, 196), 0.92))
        return {"clip": ("rrect", (16, 16, 240, 240, 56)), "items": items}
    if k == 1:
        items = [("rect", (0, 0, SIZE, SIZE), color),
                 ("circle", (128, 128, 118), WHITE + (30,)),
                 ("circle", (128, 128, 84), color2 + (255,)),
                 ("circle", (128, 128, 84), color2 + (255,))]
        if two:
            items.append(_t(two, 128, 128, _fit(ImageFont, two, 104, 130)))
        else:
            items.append(("circle", (128, 128, 24), WHITE + (230,)))
        return {"clip": ("circle", (128, 128, 112)), "items": items}
    # c3：字标——名字里的词（去掉年份）一行一个叠起来，最多 3 行，每行按宽度缩字号；没有拉丁词就按 seed 排几何图形
    words = [w.upper() for w in _words(folder) if w.lower() not in ("and", "the", "of", "for")][:3]
    items = [("rect", (0, 0, SIZE, SIZE), color2 if seed % 2 else color)]
    base = color2 if seed % 2 else color
    if words:
        accent = color if seed % 2 else color2
        items.append(("rect", (0, 0, 22, SIZE), accent))
        sizes = [_fit(ImageFont, w, 60, 196) for w in words]
        gap = 14
        total = sum(sizes) + gap * (len(words) - 1)
        y = 128 - total // 2
        for w, sz in zip(words, sizes):
            items.append(_t(w, 134, y + sz // 2, sz))
            y += sz + gap
        return {"clip": ("rrect", (16, 16, 240, 240, 36)), "items": items}
    r1 = 50 + (seed >> 3) % 50
    x1, y1 = 60 + (seed >> 8) % 90, 60 + (seed >> 12) % 90
    items += [("circle", (x1, y1, r1), color if seed % 2 else color2),
              ("poly", [(256 - (seed >> 16) % 120, 256), (256, 256), (256, 256 - (seed >> 20) % 120 - 60)], WHITE + (225,)),
              ("circle", (200 - (seed >> 24) % 60, 60 + (seed >> 28) % 40, 22), WHITE + (130,))]
    return {"clip": ("rrect", (16, 16, 240, 240, 36)), "items": items}


def _fill_css(fill: tuple) -> str:
    rgb = "#%02x%02x%02x" % fill[:3]
    return f'fill="{rgb}"' + (f' fill-opacity="{fill[3] / 255:.2f}"' if len(fill) > 3 and fill[3] < 255 else "")


def _svg(d: dict) -> str:
    clip = d["clip"]
    cid = "c"
    if clip[0] == "circle":
        cx, cy, r = clip[1]
        shape = f'<circle cx="{cx}" cy="{cy}" r="{r}"/>'
    else:
        x0, y0, x1, y1, r = clip[1]
        shape = f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="{r}"/>'
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{SIZE}" height="{SIZE}" viewBox="0 0 {SIZE} {SIZE}">',
           f'<defs><clipPath id="{cid}">{shape}</clipPath></defs><g clip-path="url(#{cid})">']
    for sh in d["items"]:
        kind, geom, fill = sh[0], sh[1], sh[-1]
        f = _fill_css(fill)
        if kind == "rrect":
            x0, y0, x1, y1, r = geom
            out.append(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="{r}" {f}/>')
        elif kind == "rect":
            x0, y0, x1, y1 = geom
            out.append(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" {f}/>')
        elif kind == "circle":
            cx, cy, r = geom
            out.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" {f}/>')
        elif kind == "text":
            x, y, text, size = geom
            out.append(f'<text x="{x}" y="{y}" font-family="Helvetica, Arial, sans-serif" font-size="{size}" '
                       f'font-weight="700" {f} text-anchor="middle" dominant-baseline="central">{text}</text>')
        else:
            pts = " ".join(f"{x},{y}" for x, y in geom)
            out.append(f'<polygon points="{pts}" {f}/>')
    out.append("</g></svg>")
    return "".join(out)


def _png(d: dict) -> bytes:
    Image, ImageDraw, ImageFont = _pil()
    layer = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    for sh in d["items"]:
        kind, geom, fill = sh[0], sh[1], sh[-1]
        fill = fill if len(fill) == 4 else tuple(fill) + (255,)
        part = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
        dr = ImageDraw.Draw(part)
        if kind == "rrect":
            x0, y0, x1, y1, r = geom
            dr.rounded_rectangle((x0, y0, x1 - 1, y1 - 1), radius=r, fill=fill)
        elif kind == "rect":
            dr.rectangle((geom[0], geom[1], geom[2] - 1, geom[3] - 1), fill=fill)
        elif kind == "circle":
            cx, cy, r = geom
            dr.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill)
        elif kind == "text":
            x, y, text, size = geom
            font = _font(ImageFont, size)
            if font is not None:
                dr.text((x, y), text, fill=fill, font=font, anchor="mm")
        else:
            dr.polygon(geom, fill=fill)
        layer = Image.alpha_composite(layer, part)
    mask = Image.new("L", (SIZE, SIZE), 0)
    md = ImageDraw.Draw(mask)
    clip = d["clip"]
    if clip[0] == "circle":
        cx, cy, r = clip[1]
        md.ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
    else:
        x0, y0, x1, y1, r = clip[1]
        md.rounded_rectangle((x0, y0, x1 - 1, y1 - 1), radius=r, fill=255)
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    img.paste(layer, (0, 0), mask)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def candidates(rel: str, folder: Optional[str] = None) -> list[dict]:
    """三个候选 [{id, png(bytes), svg}]。同一个 rel 永远一样。字取文件夹名（不取显示名）。"""
    _pil()
    folder = folder if folder is not None else _nfc(rel).rsplit("/", 1)[-1]
    seed = _seed(rel)
    out = []
    for k in range(3):
        color = icon_palette.LIGHT[(seed + 3 * k) % 8]
        color2 = icon_palette.LIGHT[(seed + 3 * k + 4) % 8]
        d = _design(k, rel, folder, color, color2, seed >> 8)
        png = _png(d)
        if len(png) >= 256 * 1024:
            raise IconError("生成的图标太大")
        out.append({"id": IDS[k], "png": png, "svg": _svg(d)})
    return out


def candidates_json(rel: str) -> dict:
    check_rel(rel)
    return {"items": [{"id": c["id"], "png": "data:image/png;base64," + base64.b64encode(c["png"]).decode("ascii"),
                       "svg": c["svg"]} for c in candidates(rel)]}


def check_rel(rel) -> str:
    """rel 必须在 list_sources 里（会议也算）。"""
    if not isinstance(rel, str) or not rel.strip():
        raise IconError("缺 rel")
    from core.services import sources
    rows = sources.list_sources(vault.vault_root())
    if _nfc(rel) not in {_nfc(r["rel"]) for r in rows}:
        raise IconError("找不到这个来源")
    return rel


# ---------------------------------------------------------------- 操作

def _validate_set(plan: dict, ctx: dict) -> dict:
    _pil()
    cand = plan.get("candidate")
    if cand not in IDS:
        raise OpError("candidate 要是 c1、c2、c3 之一")
    return {"action": "set_icon", "rel": check_rel(plan.get("rel")), "candidate": cand}


def _validate_clear(plan: dict, ctx: dict) -> dict:
    return {"action": "clear_icon", "rel": check_rel(plan.get("rel"))}


def _preview_set(plan: dict, ctx: dict) -> dict:
    c = next(x for x in candidates(plan["rel"]) if x["id"] == plan["candidate"])
    old = source_icons.get(plan["rel"])
    return {"ok": True, "action": "set_icon", "instruction": plan, "rel": plan["rel"], "candidate": plan["candidate"],
            "png": "data:image/png;base64," + base64.b64encode(c["png"]).decode("ascii"),
            "had_icon": bool(old), "icon_v": None,
            "summary": f"给「{plan['rel'].rsplit('/', 1)[-1]}」换图标（候选 {plan['candidate']}）"}


def _preview_clear(plan: dict, ctx: dict) -> dict:
    had = source_icons.get(plan["rel"]) is not None
    return {"ok": True, "action": "clear_icon", "instruction": plan, "rel": plan["rel"], "had_icon": had,
            "summary": f"去掉「{plan['rel'].rsplit('/', 1)[-1]}」自选的图标" + ("" if had else "（本来就没有）")}


def _apply_set(plan: dict, ctx: dict) -> dict:
    from core import agent_ops
    c = next(x for x in candidates(plan["rel"]) if x["id"] == plan["candidate"])
    before, after = source_icons.put(plan["rel"], c["png"], c["svg"], plan["candidate"], now=ctx.get("now"))
    oid = agent_ops.record_op("set_icon", plan, {"rel": plan["rel"], "before": before, "after": after},
                              log_id=ctx.get("log_id") or "", now=ctx.get("now"), changed=1)
    return {"op": oid, "changed": [plan["rel"]], "skipped": [], "warning": "", "icon_v": int(after["at"] * 1000)}


def _apply_clear(plan: dict, ctx: dict) -> dict:
    from core import agent_ops
    got = source_icons.remove(plan["rel"], now=ctx.get("now"))
    if got is None:
        return {"op": "", "changed": [], "skipped": [], "warning": "这个来源没有自选图标"}
    oid = agent_ops.record_op("clear_icon", plan, {"rel": plan["rel"], "removed": got},
                              log_id=ctx.get("log_id") or "", now=ctx.get("now"), changed=1)
    return {"op": oid, "changed": [plan["rel"]], "skipped": [], "warning": ""}


def _undo_set(rec: dict, ctx: dict) -> dict:
    d = rec["data"]
    cur = source_icons.get(d["rel"])
    if (cur or {}).get("file") != (d.get("after") or {}).get("file"):
        return {"restored": [], "skipped": [{"path": d["rel"], "reason": "这个来源的图标后来又换过，没还原"}]}
    source_icons.restore(d["rel"], d.get("before"), now=ctx.get("now"))
    return {"restored": [d["rel"]], "skipped": []}


def _undo_clear(rec: dict, ctx: dict) -> dict:
    d = rec["data"]
    if source_icons.get(d["rel"]) is not None:
        return {"restored": [], "skipped": [{"path": d["rel"], "reason": "这个来源后来又设了图标，没还原"}]}
    source_icons.unremove(d["rel"], d["removed"], now=ctx.get("now"))
    return {"restored": [d["rel"]], "skipped": []}


def register_all() -> None:
    from core import agent_ops
    agent_ops.register(Operation(name="set_icon", group="icons", fields=("action", "rel", "candidate"),
                                 validate=_validate_set, preview=_preview_set, apply=_apply_set, undo=_undo_set,
                                 needs_mac=True))
    agent_ops.register(Operation(name="clear_icon", group="icons", fields=("action", "rel"),
                                 validate=_validate_clear, preview=_preview_clear, apply=_apply_clear,
                                 undo=_undo_clear, needs_mac=True))
