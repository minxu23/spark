"""文件类操作：set_note、rename_source、edit_front、replace_text。规格 §6.3、§6.4。

范围（edit_front、replace_text）：剪藏、论文、新写法的信息文章。.md 文件，不收 索引.md、点开头的路径、保险箱。
单集和演讲不收（重新生成时整篇重写，改动会丢）。move_articles 不做。
写盘一律 writer.write_batch(journal=False)：不记 rewritten 账，不写标签改写账。
撤销记录只含位置、原文、新文和前后 sha256，不含全文；一条超过 512 KB 在预览阶段拒绝。
"""
from __future__ import annotations

import difflib
import json
import re
import time
import unicodedata
from typing import Optional

from core import clips, doctime, remarks, source_names, tag_chats, vault
from core.agent_ops import base, writer
from core.agent_ops.base import OpError, Operation

EDIT_MAX = 50           # 一次最多改几篇
HITS_MAX = 500          # replace_text 一次最多几处
FIND_MAX = 200
SHOW_HITS = 5           # 预览里每篇最多显示几处
CTX = 30                # 每处前后各显示几个字
FRONT_KEYS = ("title", "source", "author", "published", "tldr", "lang")
FRONT_VALUE_MAX = 300
FRONT_FORBIDDEN = ("url", "clipped", "clipped_at", "published_at", "tags", "later", "starred", "pinned", "paid",
                   "stub", "note")
NOT_ALLOWED_TYPES = ("episode", "talk")
SKIP_SECTIONS = ("## 读后感", "## 以前的划线")


# ---------------------------------------------------------------- 公共：校验

def _org(fn, *a):
    from core import tag_organize
    try:
        return fn(*a)
    except tag_organize.OrganizeError as e:
        raise OpError(str(e)) from None


def _check_where(raw) -> dict:
    from core import tag_organize
    where = _org(tag_organize._where, raw, "files")
    bad = [t for t in where.get("types", []) if t in NOT_ALLOWED_TYPES]
    if bad:
        raise OpError("单集和演讲不能用这个操作：重新生成时整篇会重写，改动会丢")
    return where


def _check_rel(rel) -> str:
    from core.agent_ops import icons
    try:
        return icons.check_rel(rel)
    except OpError:
        raise


def _one_line(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n - 1] + "…"


# ---------------------------------------------------------------- 公共：选文章、读写

def _eligible(root: str, lib: dict, where: dict) -> tuple[list[dict], list[dict]]:
    """(能改的条目, 筛到了但不在范围里的 [{path,title,reason}])。条目多一个 text（现在的全文）。"""
    from core import tag_organize
    ok, out = [], []
    for e in tag_organize._hits(lib, where):
        path = e["path"]
        reason = ""
        if e["type"] not in ("clip", "paper", "track"):
            reason = "单集和演讲不改"
        elif e["type"] == "track" and not clips.is_feed_article(f"{vault.SPARK_DIRNAME}/{path}"):
            reason = "不是信息文章的正文"
        elif not path.endswith(".md") or path.rsplit("/", 1)[-1] == "索引.md":
            reason = "不是文章文件"
        full = writer.safe_path(root, path)
        text = ""
        if not reason:
            if not full:
                reason = "路径不能写（保险箱、点开头或符号链接）"
            else:
                try:
                    with open(full, encoding="utf-8") as f:
                        text = f.read()
                except (OSError, UnicodeDecodeError):
                    reason = "读不出来"
        if not reason and not clips.frontmatter(text):
            reason = "旧写法，没有文件头"
        if reason:
            out.append({"path": path, "title": e["title"], "reason": reason})
        else:
            ok.append(dict(e, text=text))
    return ok, out


def _split_lines(text: str) -> list[str]:
    return text.split("\n")


def _opcodes(old: str, new: str) -> list[dict]:
    """行级差异：[{j: 新文里的起行, old: [...], new: [...]}]，撤销时按 j 从后往前把 new 换回 old。"""
    a, b = _split_lines(old), _split_lines(new)
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out.append({"j": j1, "old": a[i1:i2], "new": b[j1:j2]})
    return out


def _undo_text(cur: str, ops: list[dict]) -> Optional[str]:
    lines = _split_lines(cur)
    for o in sorted(ops, key=lambda x: -x["j"]):
        j = o["j"]
        if lines[j:j + len(o["new"])] != o["new"]:
            return None
        lines[j:j + len(o["new"])] = o["old"]
    return "\n".join(lines)


def _confine(ctx: dict) -> Optional[set]:
    paths = ctx.get("paths") or []
    return {str(p) for p in paths} if paths else None


def _pub(e: dict) -> dict:
    return {"path": e["path"], "title": e["title"], "source": e["source"], "date": e["date"], "type": e["type"]}


def _preview_common(plan: dict, ctx: dict, name: str, plans: list[dict], skipped: list[dict], matched: int,
                    verb: str, extra: Optional[dict] = None) -> dict:
    from core import tag_organize
    where = plan["where"]
    items = plans
    out = {"ok": True, "action": name, "instruction": plan, "conditions": tag_organize.describe_where(where),
           "plain": tag_organize.plain_where(where, matched), "matched": matched, "items": items,
           "skipped": skipped, "unchanged": matched - len(items),
           "examples": [{"title": x["title"], "source": x["source"]} for x in items[:tag_organize.EXAMPLES]]}
    out["summary"] = f"{verb}：命中 {matched} 篇，要改 {len(items)} 篇，跳过 {len(skipped)} 篇"
    out.update(extra or {})
    return out


def _apply_files(name: str, plan: dict, ctx: dict, changes: list[dict], skipped: list[dict]) -> dict:
    """changes：[{path, title, old, new, sha, delta?}]（已按 expect、paths 过滤前的全部）。写盘、记录。"""
    from core import agent_ops
    root = ctx["root"]
    confine, expect = _confine(ctx), ctx.get("expect") or {}
    todo = []
    for c in changes:
        if confine is not None and c["path"] not in confine:
            continue
        if expect and c["path"] not in expect:      # 带了预览的 sha：预览里没见过的篇一律不改
            skipped.append({"path": c["path"], "reason": "预览里没有这篇（预览之后才命中），没动"})
            continue
        if c["path"] in expect and expect[c["path"]] != c["sha"]:
            skipped.append({"path": c["path"], "reason": "预览之后这篇又改过，没动"})
            continue
        todo.append(c)
    if len(todo) > EDIT_MAX:
        raise OpError(f"超过 {EDIT_MAX} 篇，请缩小范围")
    data_files = [{"path": c["path"], "before_sha": c["sha"], "after_sha": writer.sha(c["new"]),
                   "ops": _opcodes(c["old"], c["new"])} for c in todo]
    base.check_undo_size({"files": data_files})
    res = writer.write_batch(root, [{"path": c["path"], "new": c["new"], "expect": c["sha"], "rec": {"path": c["path"]}}
                                    for c in todo], journal=False, source="agent_edit")
    done = {r["path"] for r in res["done"]}
    skipped += res["skipped"]
    kept = [f for f in data_files if f["path"] in done]
    warning = ""
    oid = ""
    if kept:
        oid = agent_ops.record_op(name, plan, {"files": kept}, log_id=ctx.get("log_id") or "", now=ctx.get("now"),
                                  changed=len(kept))
        if not oid:
            warning = "操作记录没记上，这次不能撤销"
    return {"op": oid, "changed": [f["path"] for f in kept], "skipped": skipped, "warning": warning}


def _undo_files(record: dict, ctx: dict, after_hook=None) -> dict:
    root = ctx["root"]
    restored, skipped, edits = [], [], []
    for f in record["data"]["files"]:
        full = writer.safe_path(root, f["path"])
        if not full:
            skipped.append({"path": f["path"], "reason": "文件已经不在了"})
            continue
        try:
            with open(full, encoding="utf-8") as fh:
                cur = fh.read()
        except (OSError, UnicodeDecodeError):
            skipped.append({"path": f["path"], "reason": "读不出来"})
            continue
        if writer.sha(cur) != f["after_sha"]:
            skipped.append({"path": f["path"], "reason": "这篇后来又改过，没还原"})
            continue
        back = _undo_text(cur, f["ops"])
        if back is None or writer.sha(back) != f["before_sha"]:
            skipped.append({"path": f["path"], "reason": "还原对不上，没动"})
            continue
        edits.append({"path": f["path"], "new": back, "expect": f["after_sha"], "rec": {"path": f["path"]}})
    res = writer.write_batch(root, edits, journal=False, source="agent_edit")
    restored = [r["path"] for r in res["done"]]
    skipped += res["skipped"]
    if after_hook:
        after_hook(restored)
    return {"restored": restored, "skipped": skipped}


# ---------------------------------------------------------------- set_note

def _note_target(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) - {"kind", "path"}:
        raise OpError("target 要是 {kind, path}")
    if raw.get("kind") not in ("path", "source"):
        raise OpError("target.kind 要是 path 或 source")
    p = raw.get("path")
    if not isinstance(p, str) or not p.strip() or any(s in ("..", ".") for s in p.replace("\\", "/").split("/")):
        raise OpError("target.path 要是相对 Spark/ 的路径")
    return {"kind": raw["kind"], "path": p.strip().strip("/")}


def _read_note(t: dict, root: str = "") -> str:
    try:
        if t["kind"] == "source":
            return remarks.get_source(t["path"], root)["note"]
        return remarks.get(t["path"], root)["note"]
    except remarks.RemarkError as e:
        raise OpError(str(e)) from None


def _validate_set_note(plan: dict, ctx: dict) -> dict:
    t = _note_target(plan.get("target"))
    note = plan.get("note")
    if not isinstance(note, str):
        raise OpError("note 要是文字（要清除备注就给空串）")
    try:
        note = remarks.check_note(note)
    except remarks.RemarkError as e:
        raise OpError(str(e)) from None
    out = {"action": "set_note", "target": t, "note": note}
    if "base_note" in plan:
        if not isinstance(plan["base_note"], str):
            raise OpError("base_note 要是文字")
        out["base_note"] = remarks.norm(plan["base_note"])
    _read_note(t)       # 目标不存在、不能写备注的（保险箱、不支持的路径）在这里拒绝
    return out


def _preview_set_note(plan: dict, ctx: dict) -> dict:
    old = _read_note(plan["target"], ctx.get("root", ""))
    stale = "base_note" in plan and plan["base_note"] != old
    return {"ok": True, "action": "set_note", "instruction": plan, "target": plan["target"], "old": old,
            "new": plan["note"], "same": old == plan["note"], "stale": stale,
            "summary": f"备注：「{_one_line(old, 40) or '（没有）'}」→「{_one_line(plan['note'], 40) or '（清除）'}」"}


def _write_note(t: dict, note: str, base: Optional[str], root: str) -> dict:
    try:
        if t["kind"] == "source":
            return remarks.write_source(t["path"], note, base, "", root)
        return remarks.set_any(t["path"], note, base, root)
    except remarks.RemarkError as e:
        raise OpError(str(e)) from None


def _apply_set_note(plan: dict, ctx: dict) -> dict:
    from core import agent_ops
    root = ctx.get("root", "")
    t = plan["target"]
    old = _read_note(t, root)
    got = _write_note(t, plan["note"], plan.get("base_note", old), root)   # base_note：计划生成时读到的备注
    if got["status"] == "same":
        return {"op": "", "changed": [], "skipped": [], "warning": "备注没有变化"}
    oid = agent_ops.record_op("set_note", plan, {"target": t, "old": old, "new": plan["note"]},
                              log_id=ctx.get("log_id") or "", now=ctx.get("now"), changed=1)
    return {"op": oid, "changed": [t["path"]], "skipped": [], "warning": "" if oid else "操作记录没记上，这次不能撤销"}


def _undo_set_note(record: dict, ctx: dict) -> dict:
    d = record["data"]
    root = ctx.get("root", "")
    cur = _read_note(d["target"], root)
    if cur != remarks.norm(d["new"]):
        return {"restored": [], "skipped": [{"path": d["target"]["path"], "reason": "备注后来又改过，没还原"}]}
    _write_note(d["target"], d["old"], cur, root)
    return {"restored": [d["target"]["path"]], "skipped": []}


# ---------------------------------------------------------------- rename_source

def _validate_rename(plan: dict, ctx: dict) -> dict:
    rel = unicodedata.normalize("NFC", _check_rel(plan.get("rel")))
    try:
        name = source_names.check(plan.get("name"))
    except ValueError as e:
        raise OpError(str(e)) from None
    return {"action": "rename_source", "rel": rel, "name": name}


def _shown_name(rel: str) -> str:
    from core.services import sources
    return next((r["name"] for r in sources.list_sources() if r["rel"] == rel), "")


def _preview_rename(plan: dict, ctx: dict) -> dict:
    old = _shown_name(plan["rel"])
    return {"ok": True, "action": "rename_source", "instruction": plan, "rel": plan["rel"], "old": old,
            "new": plan["name"], "folder": plan["rel"].rsplit("/", 1)[-1], "same": old == plan["name"],
            "summary": f"来源显示名：「{old}」→「{plan['name']}」（文件夹名不变）"}


def _apply_rename(plan: dict, ctx: dict) -> dict:
    from core import agent_ops
    rel, name = plan["rel"], plan["name"]
    folder = rel.rsplit("/", 1)[-1]
    before = source_names.load().get(rel)
    if (before or folder) == name:
        return {"op": "", "changed": [], "skipped": [], "warning": "显示名没有变化"}
    try:
        source_names.set_name(rel, None if name == folder else name)
    except tag_chats.StoreError as e:
        raise OpError(str(e)) from None
    oid = agent_ops.record_op("rename_source", plan, {"rel": rel, "before": before, "after": None if name == folder else name},
                              log_id=ctx.get("log_id") or "", now=ctx.get("now"), changed=1)
    return {"op": oid, "changed": [rel], "skipped": [], "warning": "" if oid else "操作记录没记上，这次不能撤销"}


def _undo_rename(record: dict, ctx: dict) -> dict:
    d = record["data"]
    if source_names.load().get(d["rel"]) != d["after"]:
        return {"restored": [], "skipped": [{"path": d["rel"], "reason": "显示名后来又改过，没还原"}]}
    try:
        source_names.set_name(d["rel"], d["before"])
    except tag_chats.StoreError as e:
        raise OpError(str(e)) from None
    return {"restored": [d["rel"]], "skipped": []}


# ---------------------------------------------------------------- edit_front

def retitled(text: str, title: str) -> str:
    """改标题：文件头的 title 和第一行「# 标题」，文件名不动，别处的链接不会断（同手机 DocEdit.retitled）。
    apps/read/server.py 的 /api/retitle 和 edit_front 用同一个函数。"""
    lines = text.split("\n")
    in_head = bool(lines) and lines[0] == "---"
    for i, line in enumerate(lines):
        if in_head:
            if i > 0 and line == "---":
                in_head = False
            elif i > 0 and line.startswith("title:"):
                lines[i] = "title: " + json.dumps(title, ensure_ascii=False)
            continue
        if line.startswith("# "):
            lines[i] = f"# {title}"
            break
    return "\n".join(lines)


def _head_end(lines: list[str]) -> int:
    for i in range(1, len(lines)):
        if lines[i] == "---":
            return i
    return -1


def _set_head(text: str, key: str, line: Optional[str], after: tuple = ()) -> str:
    """文件头里 key 那一行换成 line（None 删掉）；没有这一行就接在 after 里最后出现的键后面，再没有就放在头的最后。"""
    lines = _split_lines(text)
    end = _head_end(lines)
    if lines[0] != "---" or end < 0:
        raise OpError("没有文件头")
    idx = next((i for i in range(1, end) if lines[i].startswith(key + ":")), -1)
    if idx >= 0:
        if line is None:
            del lines[idx]
        else:
            lines[idx] = line
    elif line is not None:
        pos = end
        for i in range(1, end):
            if any(lines[i].startswith(k + ":") for k in after):
                pos = i + 1
        lines.insert(pos, line)
    return "\n".join(lines)


def _front_value(text: str, key: str) -> str:
    v = clips.frontmatter(text).get(key)
    return v if isinstance(v, str) else ("" if v is None else str(v))


def _edit_front_text(text: str, key: str, value: str) -> str:
    j = lambda v: json.dumps(v, ensure_ascii=False)  # noqa: E731
    if key == "title":
        return retitled(text, value)
    if key == "published":
        when = doctime.parse(value)
        out = _set_head(text, "published", f"published: {doctime.written_day(when).isoformat()}", ("url", "source", "title"))
        if hasattr(when, "hour"):
            return _set_head(out, "published_at", "published_at: " + j(when.isoformat(timespec="seconds")), ("published",))
        return _set_head(out, "published_at", None)
    if key == "source":
        old = _front_value(text, "source")
        out = _set_head(text, "source", "source: " + j(value), ("title",))
        if old:
            out = out.replace(f"\n- 来源：{old}\n", f"\n- 来源：{value}\n", 1)
        return out
    if key == "author":
        return _set_head(text, "author", "author: " + j(value), ("source", "url", "published_at", "published"))
    if key == "tldr":
        return _set_head(text, "tldr", "tldr: " + j(value), ("tags",))
    return _set_head(text, "lang", "lang: " + j(value), ("tldr", "tags"))


def _validate_edit_front(plan: dict, ctx: dict) -> dict:
    key = plan.get("key")
    if key in FRONT_FORBIDDEN:
        hint = {"tags": "（改标签用标签操作）", "note": "（改备注用 set_note）"}.get(key, "")
        raise OpError(f"{key} 不能改{hint}")
    if key not in FRONT_KEYS:
        raise OpError(f"key 要从 {'、'.join(FRONT_KEYS)} 里选")
    value = plan.get("value")
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > FRONT_VALUE_MAX \
            or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise OpError(f"value 要是 1 到 {FRONT_VALUE_MAX} 字的一行文字")
    value = value.strip()
    if key == "published" and doctime.parse(value) is None:
        raise OpError(f"published 认不出这个日期：{value}")
    if key == "lang" and len(value) > 20:
        raise OpError("lang 最多 20 字")
    return {"action": "edit_front", "where": _check_where(plan.get("where")), "key": key, "value": value}


def _front_changes(plan: dict, ctx: dict) -> tuple[list[dict], list[dict], int]:
    root = ctx.get("root") or vault.vault_root()
    lib = ctx.get("lib") or _lib(root)
    ok, skipped = _eligible(root, lib, plan["where"])
    changes = []
    for e in ok:
        try:
            new = _edit_front_text(e["text"], plan["key"], plan["value"])
        except OpError as err:
            skipped.append({"path": e["path"], "title": e["title"], "reason": str(err)})
            continue
        if new != e["text"]:
            changes.append(dict(_pub(e), old=e["text"], new=new, sha=writer.sha(e["text"])))
    if len(changes) > EDIT_MAX:
        raise OpError(f"超过 {EDIT_MAX} 篇，请缩小范围")
    return changes, skipped, len(ok)


def _lib(root: str) -> dict:
    from core import tag_organize
    return tag_organize._library(root)


def _line_diff(old: str, new: str) -> list[dict]:
    return [{"before": "\n".join(o["old"]), "after": "\n".join(o["new"])} for o in _opcodes(old, new)]


def _preview_edit_front(plan: dict, ctx: dict) -> dict:
    changes, skipped, matched = _front_changes(plan, ctx)
    items = [dict(_pub(c), sha=c["sha"], diff=_line_diff(c["old"], c["new"])) for c in changes]
    base.check_undo_size({"files": [{"ops": _opcodes(c["old"], c["new"])} for c in changes]})
    return _preview_common(plan, ctx, "edit_front", items, skipped, matched, f"改文件头 {plan['key']}")


def _apply_edit_front(plan: dict, ctx: dict) -> dict:
    changes, skipped, _m = _front_changes(plan, ctx)
    res = _apply_files("edit_front", plan, ctx, changes, skipped)
    if plan["key"] == "title":
        _patch_ledger(ctx["root"], res["changed"], plan["value"])
    return res


def _patch_ledger(root: str, paths: list[str], title: str) -> None:
    """信息文章顺手跟上处理记录里存的标题（同 /api/retitle）。跟不上不算失败。"""
    from core import feed_ledger
    for p in paths:
        full = writer.safe_path(root, p)
        if full and clips.is_feed_article(f"{vault.SPARK_DIRNAME}/{p}"):
            feed_ledger.patch_file(full, title=title)


def _undo_edit_front(record: dict, ctx: dict) -> dict:
    def hook(restored):
        if record["instruction"].get("key") == "title":
            for p in restored:
                full = writer.safe_path(ctx["root"], p)
                if full:
                    try:
                        with open(full, encoding="utf-8") as f:
                            _patch_ledger(ctx["root"], [p], clips.frontmatter(f.read()).get("title") or "")
                    except OSError:
                        pass
    return _undo_files(record, ctx, hook)


# ---------------------------------------------------------------- replace_text

_HL_RE = re.compile(r"==.+?==")
_NOTE_REF_RE = re.compile(r"\[\^note-\d+\]")
_NOTE_DEF_RE = re.compile(r"^\[\^note-\d+\]:")
_HEADING_RE = re.compile(r"^#{1,6}\s")
_BAD_REPLACE = ("==", "[^", "%%", "```")
_STRUCT_START = ("#", "---", "- 备注", "```", "%%", "[^", "!")


def _editable_lines(lines: list[str]) -> list[bool]:
    """每一行能不能改字。不能改：文件头、标题行、开头那块「- 」说明行、备注行、含图片的行、批注定义行、
    读后感和以前的划线两节、%% 注释、代码块。"""
    ok = [False] * len(lines)
    end = _head_end(lines) if lines and lines[0] == "---" else -1
    start = end + 1
    a, b = remarks._body_block(lines, start)
    skip_block = range(a, b) if a >= 0 else range(0)
    in_code = in_comment = in_skip = False
    for i in range(start, len(lines)):
        ln = lines[i]
        if ln.lstrip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if _HEADING_RE.match(ln):
            in_skip = ln.rstrip() in SKIP_SECTIONS if ln.startswith("## ") else in_skip
            continue
        n = ln.count("%%")
        if in_comment:
            if n % 2:
                in_comment = False
            continue
        if n:
            if n % 2:
                in_comment = True
            continue
        if in_skip or i in skip_block or ln.startswith("- 备注：") or "![" in ln or _NOTE_DEF_RE.match(ln):
            continue
        ok[i] = bool(ln.strip())
    return ok


def _replace_in_line(ln: str, rx, repl: str) -> tuple[str, list[tuple[int, int]]]:
    prot = [m.span() for m in _HL_RE.finditer(ln)] + [m.span() for m in _NOTE_REF_RE.finditer(ln)]
    out, last, spans = [], 0, []
    for m in rx.finditer(ln):
        s, e = m.span()
        if any(s < pe and e > ps for ps, pe in prot):
            continue
        out.append(ln[last:s])
        out.append(repl)
        spans.append((s, e))
        last = e
    out.append(ln[last:])
    new = "".join(out)
    if spans and new.startswith(_STRUCT_START) and not ln.startswith(_STRUCT_START):
        return ln, []          # 替换后这一行会变成小节标题、分隔线之类：不改这一行
    return new, spans


def replace_in_text(text: str, find: str, repl: str, case_sensitive: bool) -> tuple[str, list[dict]]:
    """(新文, hits)。hits：[{line, before, after}]，前后各 CTX 字上下文。"""
    rx = re.compile(re.escape(find), 0 if case_sensitive else re.IGNORECASE)
    lines = _split_lines(text)
    ok = _editable_lines(lines)
    hits = []
    for i, ln in enumerate(lines):
        if not ok[i]:
            continue
        new, spans = _replace_in_line(ln, rx, repl)
        if not spans:
            continue
        for s, e in spans:
            hits.append({"line": i + 1, "before": ln[max(0, s - CTX):e + CTX],
                         "after": ln[max(0, s - CTX):s] + repl + ln[e:e + CTX]})
        lines[i] = new
    return "\n".join(lines), hits


def _validate_replace(plan: dict, ctx: dict) -> dict:
    find, repl = plan.get("find"), plan.get("replace")
    if not isinstance(find, str) or not find or len(find) > FIND_MAX:
        raise OpError(f"find 要是 1 到 {FIND_MAX} 字的文字")
    if not isinstance(repl, str) or len(repl) > FIND_MAX:
        raise OpError(f"replace 要是 0 到 {FIND_MAX} 字的文字")
    if any(c in find or c in repl for c in ("\n", "\r")):
        raise OpError("find 和 replace 不能含换行")
    if any(ord(c) < 32 or ord(c) == 127 for c in find + repl):
        raise OpError("find 和 replace 不能含控制字符")
    if any(b in repl for b in _BAD_REPLACE):
        raise OpError("replace 不能含 ==、[^、%%、```（会弄坏划线、批注、注释、代码块）")
    if find == repl:
        raise OpError("find 和 replace 一样，没有可改的")
    cs = plan.get("case_sensitive", False)
    if not isinstance(cs, bool):
        raise OpError("case_sensitive 要是 true 或 false")
    return {"action": "replace_text", "find": find, "replace": repl, "case_sensitive": cs,
            "where": _check_where(plan.get("where"))}


def _replace_changes(plan: dict, ctx: dict) -> tuple[list[dict], list[dict], int, int]:
    root = ctx.get("root") or vault.vault_root()
    lib = ctx.get("lib") or _lib(root)
    ok, skipped = _eligible(root, lib, plan["where"])
    changes, total = [], 0
    for e in ok:
        new, hits = replace_in_text(e["text"], plan["find"], plan["replace"], plan["case_sensitive"])
        if hits:
            total += len(hits)
            changes.append(dict(_pub(e), old=e["text"], new=new, sha=writer.sha(e["text"]), hits=hits))
    if len(changes) > EDIT_MAX:
        raise OpError(f"超过 {EDIT_MAX} 篇（命中 {len(changes)} 篇），请缩小范围")
    if total > HITS_MAX:
        raise OpError(f"超过 {HITS_MAX} 处（命中 {total} 处），请缩小范围")
    return changes, skipped, len(ok), total


def _preview_replace(plan: dict, ctx: dict) -> dict:
    changes, skipped, matched, total = _replace_changes(plan, ctx)
    base.check_undo_size({"files": [{"ops": _opcodes(c["old"], c["new"])} for c in changes]})
    items = []
    for c in changes:
        it = dict(_pub(c), sha=c["sha"], count=len(c["hits"]), hits=c["hits"][:SHOW_HITS])
        if len(c["hits"]) > SHOW_HITS:
            it["more"] = f"另有 {len(c['hits']) - SHOW_HITS} 处"
        items.append(it)
    return _preview_common(plan, ctx, "replace_text", items, skipped, matched, "替换文字",
                           {"total_hits": total})


def _apply_replace(plan: dict, ctx: dict) -> dict:
    changes, skipped, _m, _t = _replace_changes(plan, ctx)
    return _apply_files("replace_text", plan, ctx, changes, skipped)


# ---------------------------------------------------------------- 登记

def register_all() -> None:
    from core import agent_ops
    agent_ops.register(Operation(name="set_note", group="files", fields=("action", "target", "note", "base_note"),
                                 validate=_validate_set_note, preview=_preview_set_note, apply=_apply_set_note,
                                 undo=_undo_set_note, needs_mac=True))
    agent_ops.register(Operation(name="rename_source", group="files", fields=("action", "rel", "name"),
                                 validate=_validate_rename, preview=_preview_rename, apply=_apply_rename,
                                 undo=_undo_rename, needs_mac=True))
    agent_ops.register(Operation(name="edit_front", group="files", fields=("action", "where", "key", "value"),
                                 validate=_validate_edit_front, preview=_preview_edit_front, apply=_apply_edit_front,
                                 undo=_undo_edit_front, needs_mac=True))
    agent_ops.register(Operation(name="replace_text", group="files",
                                 fields=("action", "where", "find", "replace", "case_sensitive"),
                                 validate=_validate_replace, preview=_preview_replace, apply=_apply_replace,
                                 undo=_undo_files, needs_mac=True))
