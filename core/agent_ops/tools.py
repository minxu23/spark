"""智能体的取数工具（只读）。规格 §6.5。

模型在一轮里可以先要几次数据再给最终回复。工具只读，不进 undo、不写盘，也不登记成操作。
每个工具：名字、参数、run(args, root) → {"text": 给模型看的文字, "display": 对话里显示的一句或 ""}。
限制：
- 列表一律最多 LIST_MAX（120）条，超出只给 120 条和总数。
- 不返回保险箱里的文章；不返回整篇正文。
- read_section 一次只返回一节，最多 SECTION_MAX 字；一轮最多 SECTION_CALLS 次。
- 取回的原文只放进这一轮的提示词，不写进对话存档；对话里只留「读了《标题》的某节」。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable, Optional

from core import clips, remarks, vault
from core.agent_ops import base, writer
from core.agent_ops.base import OpError

LIST_MAX = 120
FRONT_VALUE_MAX = 300
SECTION_MAX = 1500
SECTION_CALLS = 5       # 一轮（用户一句话）最多读几次节
NOTE_MAX = 2000
TOOL_ROUNDS = 3         # 一句话最多要几轮数据
TOOL_MIN = 2000         # 给取数结果至少留的字数；历史太长时 chat() 先截历史
RESULT_MAX = 6000       # 没有预算时的默认总量


@dataclass(frozen=True)
class Tool:
    name: str
    fields: tuple
    run: Callable
    group: str = "read"
    writes: bool = False


_TOOLS: dict[str, Tool] = {}


def register(t: Tool) -> None:
    base.check_name(t.name, "read")
    if t.writes:
        raise ValueError("取数工具不能写")
    _TOOLS[t.name] = t


def names() -> list[str]:
    _ensure()
    return sorted(_TOOLS)


def get(name: str) -> Optional[Tool]:
    _ensure()
    return _TOOLS.get(name)


def _one(s, n: int) -> str:
    s = re.sub(r"\s+", " ", str(s if s is not None else "")).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def _lib(ctx: dict) -> dict:
    from core import tag_organize
    if "lib" not in ctx:
        ctx["lib"] = tag_organize._library(ctx.get("root", ""))
    return ctx["lib"]


def _where(raw) -> dict:
    from core import tag_organize
    try:
        return tag_organize._where(raw, "query")
    except tag_organize.OrganizeError as e:
        raise OpError(str(e)) from None


def _listing(rows: list[dict], what: str) -> str:
    out = [f"共 {len(rows)} {what}" + (f"，只列前 {LIST_MAX}" if len(rows) > LIST_MAX else "")]
    for r in rows[:LIST_MAX]:
        out.append(" | ".join(str(v) for v in r.values() if v not in ("", None)))
    return "\n".join(out)


def _read_file(root: str, path) -> tuple[str, str]:
    """(绝对路径, 全文)。保险箱、点开头、越界、不是 .md：OpError。"""
    if not isinstance(path, str) or not path.strip():
        raise OpError("path 要是文章路径")
    full = writer.safe_path(root, path.strip())
    if not full or not full.endswith(".md"):
        raise OpError("这篇读不了（不存在、在保险箱里或不是文章）")
    try:
        with open(full, encoding="utf-8") as f:
            return full, f.read()
    except (OSError, UnicodeDecodeError):
        raise OpError("这篇读不出来") from None


def _title(text: str, path: str) -> str:
    t = clips.frontmatter(text).get("title")
    return t if isinstance(t, str) and t.strip() else os.path.basename(path)


# ---------------------------------------------------------------- 各工具

def _list_sources(args: dict, ctx: dict) -> dict:
    from core.services import sources
    rows = [{"rel": r["rel"], "name": r["name"], "kind": r["kind"], "count": r["count"]} for r in sources.list_sources()]
    return {"text": _listing(rows, "个来源"), "display": ""}


def _list_articles(args: dict, ctx: dict) -> dict:
    from core import tag_organize
    where = _where(args.get("where"))
    hits = tag_organize._hits(_lib(ctx), where)
    root = ctx.get("root", "")
    noted = remarks.noted_paths(root)

    def has_note(e: dict) -> bool:        # 只查要列出的前 LIST_MAX 篇：单集、旧文章看旁路文件，其余看文件头和正文备注行
        if e["path"] in noted:
            return True
        full = writer.safe_path(root, e["path"])
        if not full:
            return False
        try:
            with open(full, encoding="utf-8") as f:
                return bool(remarks.file_note(f.read())["note"])
        except (OSError, UnicodeDecodeError):
            return False
    rows = [{"path": e["path"], "title": _one(e["title"], 60), "source": _one(e["source"], 30), "date": e["date"],
             "note": "有备注" if (i < LIST_MAX and has_note(e)) else ""} for i, e in enumerate(hits)]
    return {"text": _listing(rows, "篇"), "display": ""}


def _count(args: dict, ctx: dict) -> dict:
    from core import tag_organize
    return {"text": f"命中 {len(tag_organize._hits(_lib(ctx), _where(args.get('where'))))} 篇", "display": ""}


def _list_tags(args: dict, ctx: dict) -> dict:
    counts = sorted(_lib(ctx)["counts"].items(), key=lambda kv: (-kv[1], kv[0]))
    rows = [{"tag": t, "n": f"{n} 篇"} for t, n in counts]
    return {"text": _listing(rows, "个标签"), "display": ""}


def _read_front(args: dict, ctx: dict) -> dict:
    _full, text = _read_file(ctx.get("root", ""), args.get("path"))
    fm = clips.frontmatter(text)
    lines = [f"{k}: {_one(v, FRONT_VALUE_MAX)}" for k, v in fm.items()]
    return {"text": "\n".join(lines) or "（没有文件头）", "display": ""}


def _sections(text: str) -> list[tuple[str, int, int]]:
    """[(标题行去掉 '## ' 后的文字, 起行, 止行)]，只认两个井号的小节，跳过代码块。"""
    lines = text.split("\n")
    out, cur, in_code = [], None, False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("```"):
            in_code = not in_code
        if not in_code and re.match(r"^#{1,2} ", ln):
            if cur:
                out.append((cur[0], cur[1], i))
            cur = (ln[3:].strip(), i + 1) if ln.startswith("## ") else None
    if cur:
        out.append((cur[0], cur[1], len(lines)))
    return out


def _read_section(args: dict, ctx: dict) -> dict:
    heading = args.get("heading")
    if not isinstance(heading, str) or not heading.strip():
        raise OpError("heading 要是小节标题")
    if ctx.get("section_calls", 0) >= SECTION_CALLS:
        raise OpError(f"一轮最多读 {SECTION_CALLS} 节")
    ctx["section_calls"] = ctx.get("section_calls", 0) + 1
    _full, text = _read_file(ctx.get("root", ""), args.get("path"))
    title = _title(text, args["path"])
    h = heading.strip().removeprefix("## ").strip()
    lines = text.split("\n")
    for name, a, b in _sections(text):
        if name == h:
            body = "\n".join(lines[a:b]).strip()
            clipped = len(body) > SECTION_MAX
            return {"text": f"《{title}》「{h}」：\n{body[:SECTION_MAX]}" + ("\n（太长，后面没给）" if clipped else ""),
                    "display": f"读了《{_one(title, 40)}》的某节", "raw": True}
    return {"text": f"《{title}》里没有叫「{h}」的小节（标题要和文章里的二级标题一字不差）", "display": f"读了《{_one(title, 40)}》的某节"}


def _read_note(args: dict, ctx: dict) -> dict:
    from core.agent_ops import files
    t = files._note_target(args.get("target"))
    note = files._read_note(t, ctx.get("root", ""))
    return {"text": _one(note, NOTE_MAX) if note else "（没有备注）", "display": ""}


def _ensure() -> None:
    if _TOOLS:
        return
    for t in (Tool("list_sources", (), _list_sources), Tool("list_articles", ("where",), _list_articles),
              Tool("count", ("where",), _count), Tool("list_tags", (), _list_tags),
              Tool("read_front", ("path",), _read_front), Tool("read_section", ("path", "heading"), _read_section),
              Tool("read_note", ("target",), _read_note)):
        register(t)


def run(name, args, ctx: dict) -> dict:
    """跑一个工具。返回 {"text", "display", "raw"}。参数不对、读不了：text 里写原因（不抛错，模型能看到）。"""
    t = get(name) if isinstance(name, str) else None
    if t is None:
        return {"text": f"没有「{_one(name, 40)}」这个工具。可用：{'、'.join(names())}", "display": ""}
    if not isinstance(args, dict) or set(args) - set(t.fields):
        return {"text": f"{t.name} 的参数只能有：{'、'.join(t.fields) or '（没有参数）'}", "display": ""}
    try:
        out = t.run(args, ctx)
    except OpError as e:
        return {"text": f"{t.name} 没成功：{e}", "display": ""}
    out.setdefault("raw", False)
    return out


def run_round(calls, ctx: dict) -> tuple[str, list[str]]:
    """一轮里模型要的几个工具：(给模型看的合并文字, 对话里显示的行)。
    ctx["budget"] 是这一句话所有轮合计还能给多少字，用一点扣一点；用完了后面的工具只给一句说明。"""
    parts, shown = [], []
    ctx.setdefault("budget", RESULT_MAX)
    for i, c in enumerate(calls[:8]):
        c = c if isinstance(c, dict) else {}
        r = run(c.get("name"), c.get("args") or {}, ctx)
        text = r["text"][:max(0, ctx["budget"])]
        if len(text) < len(r["text"]):
            text += "\n（数据太多，后面没给）"
        ctx["budget"] = max(0, ctx["budget"] - len(text))
        parts.append(f"[{i + 1}] {c.get('name')}：\n{text}")
        if r["display"] and r["display"] not in shown:
            shown.append(r["display"])
    return "\n\n".join(parts), shown
