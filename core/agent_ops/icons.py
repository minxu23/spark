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


def _size(letter: str) -> int:
    """字越多字号越小，三个字母也放得进格子。"""
    return {0: 120, 1: 120, 2: 96}.get(len(letter), 76)


def _hex(c) -> str:
    return "#%02x%02x%02x" % c


def _font(ImageFont, size: int = 120):
    for name in _FONTS:
        try:
            return ImageFont.truetype(name, size)
        except (OSError, ValueError):
            continue
    try:
        return ImageFont.load_default(size=size - 20)
    except Exception:  # noqa: BLE001
        return None


def _svg(shapes: list, letter: str, at: tuple) -> str:
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{SIZE}" height="{SIZE}" viewBox="0 0 {SIZE} {SIZE}">']
    for sh in shapes:
        kind, fill = sh[0], _hex(sh[-1])
        if kind == "rrect":
            x0, y0, x1, y1, r = sh[1]
            out.append(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="{r}" fill="{fill}"/>')
        elif kind == "rect":
            x0, y0, x1, y1 = sh[1]
            out.append(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" fill="{fill}"/>')
        elif kind == "circle":
            cx, cy, r = sh[1]
            out.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{fill}"/>')
        else:
            pts = " ".join(f"{x},{y}" for x, y in sh[1])
            out.append(f'<polygon points="{pts}" fill="{fill}"/>')
    if letter:
        out.append(f'<text x="{at[0]}" y="{at[1]}" font-family="Helvetica, Arial, sans-serif" font-size="{_size(letter)}" '
                   f'font-weight="600" fill="#ffffff" text-anchor="middle" dominant-baseline="central">{letter}</text>')
    out.append("</svg>")
    return "".join(out)


def _shapes(k: int, color: tuple, color2: tuple, letter: str) -> tuple[list, tuple]:
    white = (255, 255, 255)
    if k == 0:
        sh = [("rrect", (16, 16, 240, 240, 56), color)]
        if not letter:
            sh.append(("circle", (128, 128, 40), white))
        return sh, (128, 128)
    if k == 1:
        sh = [("circle", (128, 128, 112), color)]
        if not letter:
            sh.append(("rect", (84, 120, 172, 136), white))
        return sh, (128, 128)
    sh = [("poly", [(0, 0), (SIZE, 0), (0, SIZE)], color), ("poly", [(SIZE, 0), (SIZE, SIZE), (0, SIZE)], color2)]
    return sh, (128, 128)


def _png(shapes: list, letter: str, at: tuple) -> bytes:
    Image, ImageDraw, ImageFont = _pil()
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for sh in shapes:
        kind, fill = sh[0], sh[-1] + (255,)
        if kind == "rrect":
            x0, y0, x1, y1, r = sh[1]
            d.rounded_rectangle((x0, y0, x1 - 1, y1 - 1), radius=r, fill=fill)
        elif kind == "rect":
            d.rectangle((sh[1][0], sh[1][1], sh[1][2] - 1, sh[1][3] - 1), fill=fill)
        elif kind == "circle":
            cx, cy, r = sh[1]
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill)
        else:
            d.polygon(sh[1], fill=fill)
    if letter:
        font = _font(ImageFont, _size(letter))
        if font is not None:
            d.text(at, letter, fill=(255, 255, 255, 255), font=font, anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def candidates(rel: str, folder: Optional[str] = None) -> list[dict]:
    """三个候选 [{id, png(bytes), svg}]。同一个 rel 永远一样。字母取文件夹名（不取显示名）。"""
    _pil()
    folder = folder if folder is not None else _nfc(rel).rsplit("/", 1)[-1]
    letter = _letter(folder)
    seed = _seed(rel)
    out = []
    for k in range(3):
        color = icon_palette.LIGHT[(seed + 3 * k) % 8]
        color2 = icon_palette.LIGHT[(seed + 3 * k + 4) % 8]
        shapes, at = _shapes(k, color, color2, letter)
        png = _png(shapes, letter, at)
        if len(png) >= 256 * 1024:
            raise IconError("生成的图标太大")
        out.append({"id": IDS[k], "png": png, "svg": _svg(shapes, letter, at)})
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
