"""来源图标：三个确定的候选（Pillow 画 PNG，同一份描述出 SVG 存档）和 set_icon、clear_icon 两个操作。规格 §6.4。"""
from __future__ import annotations

import base64
import hashlib
import io
import re
import unicodedata
from typing import Optional

from core import source_icons, vault
from core.agent_ops import base, icon_emblems
from core.agent_ops.base import OpError, Operation

SIZE = 256
NO_PILLOW = "这台电脑没装 Pillow，不能生成图标"
IDS = ("c1", "c2", "c3")
_FONTS = ("/System/Library/Fonts/Helvetica.ttc", "Arial.ttf", "/Library/Fonts/Arial.ttf")
_CJK_FONTS = ("/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/STHeiti Medium.ttc",
              "/System/Library/Fonts/Hiragino Sans GB.ttc")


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


def _font(ImageFont, size: int = 120, text: str = ""):
    names = _FONTS
    if re.search(r"[\u4e00-\u9fff]", text):
        names = _CJK_FONTS + _FONTS
    for name in names:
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
        f = _font(ImageFont, size, text)
        if f is None or not hasattr(f, "getlength") or f.getlength(text) <= max_w:
            return size
        size -= 4
    return size


WHITE = (255, 255, 255)


def _design(k: int, rel: str, folder: str, *_unused) -> dict:
    """一个候选的描述：{"clip": 外形, "items": [图形和字]}。设计在 icon_emblems.py。"""
    _, _, ImageFont = _pil()
    return icon_emblems.design(k, folder, lambda text, size, max_w: _fit(ImageFont, text, size, max_w))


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
            out.append(f'<text x="{x}" y="{y}" font-family="Helvetica, Arial, PingFang SC, sans-serif" font-size="{size}" '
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
            font = _font(ImageFont, size, text)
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
    out = []
    for k in range(3):
        d = _design(k, rel, folder)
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
