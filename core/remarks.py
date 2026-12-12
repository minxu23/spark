"""备注：一篇文章、一期节目、一个信息源上用户写的一句话（docs/规格-备注与智能助手.md §3、§4）。

存两处：
- 文件里：剪藏、论文、带文件头的信息文章。文件头 note: "…" 和正文第一块说明行里的「- 备注：…」两处一起写
  （同 core/clip_compose.render）。读的时候以正文为准，两处不一样给 warning。
- 旁路文件 Spark/.remarks.json：没有文件头的旧信息文章、播客单集、会议单集（这些文件会被流水线重新生成）和信息源、节目文件夹。
  条目用处理记录里的条目 id 做键，文件夹改名、笔记挪进 notes/、按日期改名都不丢。

冲突：每次写都带 base_note（调用方看到的旧备注）。现在的值跟它一样才写；跟新值一样算 same；别的算冲突，由调用方决定
（Mac 回 409；手机交来的单独存一份，core/remarks_remote）。不看修改时间，备注写入保留文件修改时间，也不记 rewritten 账、不写标签改写账。
"""
from __future__ import annotations

import os
import re
import time
import unicodedata
from typing import Optional

from core import catalog, clips, layout, tag_chats, vault
from core import manifest as core_manifest

SIDE_NAME = ".remarks.json"
MAX_LEN = 2000
BODY_PREFIX = "- 备注："
SOURCE = "remark_edit"


class RemarkError(Exception):
    """备注读写不了。status 是给接口用的状态码。"""
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


class Conflict(RemarkError):
    """备注在别处改过了。cur 是现在的值。"""
    def __init__(self, cur: str):
        super().__init__("这篇的备注在别处改过了，刷新后再写", 409)
        self.cur = cur


class NotFound(RemarkError):
    def __init__(self, msg: str = "找不到这篇"):
        super().__init__(msg, 404)


class StoreFailed(RemarkError):
    """旁路文件写不进去（更新版本的 Spark 写的、权限等）。"""
    def __init__(self, msg: str):
        super().__init__(msg, 503)


def norm(note) -> str:
    """去两头空白，换行换成空格（文件头和正文说明行都是一行）。"""
    s = str(note or "").replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\s*\n\s*", " ", s.strip())


def check_note(note) -> str:
    n = norm(note)
    if len(n) > MAX_LEN:
        raise RemarkError(f"备注最多 {MAX_LEN} 个字，现在 {len(n)} 个")
    return n


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def _spark(root: str = "") -> str:
    return vault.spark_dir(root)


def side_path(root: str = "") -> str:
    return os.path.join(_spark(root), SIDE_NAME)


# ---------------------------------------------------------------- 旁路文件

def read_side(root: str = "") -> dict:
    """{"items": {id: {folder, note, at}}, "sources": {rel: {note, name, at}}}。没有、坏了、版本更高都读成空。"""
    try:
        data, state = tag_chats.read_store(side_path(root))
    except OSError:
        data, state = None, ""
    data = data if (data is not None and not state) else {}
    items = data.get("items") if isinstance(data.get("items"), dict) else {}
    sources = data.get("sources") if isinstance(data.get("sources"), dict) else {}
    return {"items": items, "sources": sources}


class _NoWrite(Exception):
    """change 里抛它：不写盘。"""


def update_side(change, root: str = ""):
    """加锁读改写。change(data) 就地改 data["items"]、data["sources"]（已补好）；抛 _NoWrite 表示不用写。"""
    def run(data: dict):
        if not isinstance(data.get("items"), dict):
            data["items"] = {}
        if not isinstance(data.get("sources"), dict):
            data["sources"] = {}
        return change(data)
    try:
        return tag_chats.update_store(side_path(root), run)
    except _NoWrite:
        return None
    except tag_chats.StoreError as e:
        raise StoreFailed(str(e)) from e


def _is_note_rec(rec) -> bool:
    return isinstance(rec, dict) and isinstance(rec.get("note"), str)


# ---------------------------------------------------------------- 文件里的备注

def _split_head(text: str) -> Optional[tuple[int, int]]:
    """文件头在 text[4:end]；没有文件头返回 None。"""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    return (4, end) if end >= 0 else None


def _body_block(lines: list[str], start: int) -> tuple[int, int]:
    """正文开头那一块「- 」说明行的 [起, 止) 行号（# 标题之后）；找不到返回 (-1, -1)。"""
    i = start
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines) or not lines[i].startswith("# "):
        return -1, -1
    i += 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    j = i
    while j < len(lines) and lines[j].startswith("- "):
        j += 1
    return (i, j) if j > i else (i, i)


def file_note(text: str) -> dict:
    """{"head": 文件头里的备注, "body": 正文里的备注, "note": 读到的值, "warning": ""|"head_body_differ"}。"""
    head = norm(clips.frontmatter(text).get("note"))
    body = ""
    span = _split_head(text)
    if span:
        after = text[span[1] + 5:]
        lines = after.split("\n")
        a, b = _body_block(lines, 0)
        for ln in lines[a:b] if a >= 0 else []:
            if ln.startswith(BODY_PREFIX):
                body = norm(ln[len(BODY_PREFIX):])
                break
    note = body or head
    warn = "head_body_differ" if head and body and head != body else ""
    return {"head": head, "body": body, "note": note, "warning": warn}


def with_file_note(text: str, note: str) -> str:
    """文件头 note: 和正文「- 备注：」两处一起改成 note（已经 norm 过）；note 空就两处都去掉。别的字节不动。"""
    import json
    span = _split_head(text)
    if not span:
        raise RemarkError("这篇没有文件头，不能写备注")
    head = text[4:span[1]].split("\n")
    head = [ln for ln in head if not ln.startswith("note:")]
    if note:
        head.append("note: " + json.dumps(note, ensure_ascii=False))
    rest = text[span[1] + 5:]
    lines = rest.split("\n")
    a, b = _body_block(lines, 0)
    if a >= 0:
        block = [ln for ln in lines[a:b] if not ln.startswith(BODY_PREFIX)]
        if note:
            block.append(BODY_PREFIX + note)
        had_blank = b < len(lines) and not lines[b].strip()
        lines[a:b] = block
        if note and a == b and not had_blank:
            lines.insert(a + len(block), "")
    else:
        # 正文没有「# 标题」+ 说明行的样子：先删掉开头已有的「- 备注：」行（连着它后面一个空行），写空时也删
        i = 0
        while i < len(lines) and not lines[i].strip():
            i += 1
        j = i
        while j < len(lines) and lines[j].startswith(BODY_PREFIX):
            j += 1
        if j > i:
            if j < len(lines) and not lines[j].strip():
                j += 1
            del lines[i:j]
        if note:
            # 加在文件头后面第一行之前
            lines = [BODY_PREFIX + note, ""] + lines
    return "---\n" + "\n".join(head) + "\n---\n" + "\n".join(lines)


# ---------------------------------------------------------------- 认一篇文章归哪种存法

def _clean_rel(path: str) -> str:
    rel = str(path or "").replace("\\", "/").strip("/")
    return _nfc(rel)


def _find_item(spark: str, rel: str) -> Optional[tuple[str, str]]:
    """这个文件属于哪个条目：(文件夹相对 Spark/ 的路径, 条目 id)；不属于任何条目返回 None。"""
    parts = rel.split("/")
    for depth in range(len(parts) - 1, 0, -1):
        folder_rel = "/".join(parts[:depth])
        folder = os.path.join(spark, *folder_rel.split("/"))
        if catalog.place(folder, spark) is None:
            continue
        try:
            found = catalog.scan(folder, spark, broken_ok=True)
        except (OSError, core_manifest.ManifestCorrupt):
            continue
        for it in found.items:
            for r in it.files.values():
                if _nfc(f"{folder_rel}/{r}") == rel:
                    return folder_rel, it.id
    return None


def locate(path: str, root: str = "") -> tuple:
    """path 相对 Spark/。返回 ("file", 相对路径) 或 ("item", 文件夹, 条目 id)；不支持（散文档、报告、保险箱、点开头）抛 RemarkError。"""
    rel = _clean_rel(path)
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p.startswith(".") for p in parts) or layout.is_vault_rel(rel) or not rel.endswith(".md"):
        raise RemarkError("这个位置不能写备注")
    spark = _spark(root)
    vrel = f"{vault.SPARK_DIRNAME}/{rel}"
    if clips.is_clip_path(vrel):
        return ("file", rel)
    full = os.path.join(spark, *parts)
    if clips.is_feed_article(vrel):
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            raise NotFound() from None
        from core import feed_migrate
        if clips.frontmatter(text) and not feed_migrate.is_old_format(text):
            return ("file", rel)
    hit = _find_item(spark, rel)
    if hit:
        return ("item", hit[0], hit[1])
    raise RemarkError("这个位置不能写备注")


def _folder_exists(spark: str, folder: str) -> bool:
    return bool(folder) and os.path.isdir(os.path.join(spark, *folder.split("/")))


def _related(a: str, b: str) -> bool:
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _item_rec(data: dict, folder: str, item_id: str, root: str = "") -> Optional[dict]:
    """这个条目在旁路文件里的记录。记录里的文件夹跟现在的不一样：旧文件夹还在且不是父子关系，当成别的条目（id 撞了）；
    旧文件夹没了或是父子关系，当成同一个。"""
    rec = data["items"].get(item_id)
    if not _is_note_rec(rec):
        return None
    old = _nfc(str(rec.get("folder") or ""))
    if not old or _nfc(folder) == old or _related(old, _nfc(folder)) or not _folder_exists(_spark(root), old):
        return rec
    return None


def _source_rec(data: dict, rel: str, root: str = "") -> tuple[Optional[dict], str]:
    """(记录, 记录的键)。路径对不上时，找文件夹名相同、旧路径已经不在、而且全库只有这一个同名文件夹的记录。"""
    rel = _nfc(rel)
    rec = data["sources"].get(rel)
    if _is_note_rec(rec):
        return rec, rel
    name = rel.rsplit("/", 1)[-1]
    spark = _spark(root)
    cands = [k for k, v in data["sources"].items()
             if _is_note_rec(v) and _nfc(k).rsplit("/", 1)[-1] == name and not _folder_exists(spark, _nfc(k))]
    if len(cands) == 1 and _same_name_count(spark, name) == 1:
        return data["sources"][cands[0]], cands[0]
    return None, rel


def _same_name_count(spark: str, name: str) -> int:
    return sum(1 for rel, _p in catalog.folders(spark) if _nfc(rel).rsplit("/", 1)[-1] == name)


def _source_ok(rel: str, root: str = "") -> str:
    rel = _clean_rel(rel)
    parts = [p for p in rel.split("/") if p]
    spark = _spark(root)
    if not parts or any(p.startswith(".") for p in parts) or layout.is_vault_rel(rel):
        raise NotFound("找不到这个来源")
    full = os.path.realpath(os.path.join(spark, *parts))
    if not full.startswith(os.path.realpath(spark) + os.sep) or not os.path.isdir(full):
        raise NotFound("找不到这个来源")
    if catalog.place(full, spark) is None:
        raise NotFound("找不到这个来源")
    return rel


# ---------------------------------------------------------------- 读

def get(path: str, root: str = "") -> dict:
    """{"note", "store": "file"|"side", "target": {...}, "editable": True[, "warning"]}。"""
    loc = locate(path, root)
    if loc[0] == "file":
        full = os.path.join(_spark(root), *loc[1].split("/"))
        try:
            with open(full, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            raise NotFound() from None
        got = file_note(text)
        out = {"note": got["note"], "store": "file", "target": {"kind": "file", "path": loc[1]}, "editable": True}
        if got["warning"]:
            out["warning"] = got["warning"]
        return out
    _k, folder, item_id = loc
    rec = _item_rec(read_side(root), folder, item_id, root)
    return {"note": norm(rec["note"]) if rec else "", "store": "side",
            "target": {"kind": "item", "folder": folder, "id": item_id}, "editable": True}


def get_item(folder: str, item_id: str, root: str = "") -> str:
    rec = _item_rec(read_side(root), _clean_rel(folder), item_id, root)
    return norm(rec["note"]) if rec else ""


def get_source(rel: str, root: str = "") -> dict:
    rel = _source_ok(rel, root)
    rec, _k = _source_rec(read_side(root), rel, root)
    return {"note": norm(rec["note"]) if rec else "", "store": "side", "target": {"kind": "source", "rel": rel},
            "editable": True}


# ---------------------------------------------------------------- 写

def _decide(cur: str, base: Optional[str], new: str) -> str:
    """"write" | "same"；冲突抛 Conflict。base 是 None 表示调用方没带旧值，不核对。"""
    if cur == new:
        return "same"
    if base is not None and cur != norm(base):
        raise Conflict(cur)
    return "write"


def _notify() -> None:
    try:
        from core import vault_events
        vault_events.notify(SOURCE, "edit")
    except Exception:  # noqa: BLE001  通知发不出去不影响写
        pass


def set_file(rel: str, note: str, base: Optional[str], root: str = "") -> dict:
    from core.agent_ops import writer
    new = check_note(note)
    root = root or vault.vault_root()
    with clips.DOC_LOCK:
        full = writer.safe_path(root, rel)
        if not full:
            raise NotFound()
        try:
            with open(full, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            raise NotFound() from None
        got = file_note(text)
        cur = got["note"]
        verdict = _decide(cur, base, new)
        if verdict == "same" and not got["warning"]:
            return {"status": "same", "note": cur}
        res = writer.write_batch(root, [{"path": rel, "new": with_file_note(text, new), "expect": writer.sha(text)}],
                                 journal=False)
        if res["skipped"]:
            raise RemarkError(res["skipped"][0]["reason"], 409)
    _notify()
    return {"status": "applied", "note": new}


def set_item(folder: str, item_id: str, note: str, base: Optional[str], root: str = "", name: str = "") -> dict:
    new = check_note(note)
    folder = _clean_rel(folder)
    if not item_id or not isinstance(item_id, str):
        raise RemarkError("缺条目 id")
    fparts = [p for p in folder.split("/") if p]
    if not fparts or any(p.startswith(".") for p in fparts) or layout.is_vault_rel(folder):
        raise NotFound("找不到这个文件夹")
    if not _folder_exists(_spark(root), folder):
        raise NotFound("找不到这个文件夹")
    out: dict = {}

    def change(data: dict):
        rec = _item_rec(data, folder, item_id, root)
        other = data["items"].get(item_id)
        if rec is None and _is_note_rec(other):     # 同编号的记录属于另一个仍在的文件夹：不覆盖
            raise RemarkError("另一个文件夹里有同编号的一期带备注，这里不能写（会冲掉那条）", 409)
        cur = norm(rec["note"]) if rec else ""
        verdict = _decide(cur, base, new)
        out["note"] = cur if verdict == "same" else new
        out["status"] = "same" if verdict == "same" else "applied"
        if verdict == "same":
            raise _NoWrite
        if new:
            data["items"][item_id] = {"folder": folder, "note": new, "at": int(time.time())}
        else:
            data["items"].pop(item_id, None)
    update_side(change, root)
    if out["status"] == "applied":
        _notify()
    return out


def write_source(rel: str, note: str, base: Optional[str], name: str = "", root: str = "") -> dict:
    """信息源、节目文件夹上的备注。rel 相对 Spark/。"""
    new = check_note(note)
    rel = _source_ok(rel, root)
    out: dict = {}

    def change(data: dict):
        rec, key = _source_rec(data, rel, root)
        cur = norm(rec["note"]) if rec else ""
        verdict = _decide(cur, base, new)
        out["note"] = cur if verdict == "same" else new
        out["status"] = "same" if verdict == "same" else "applied"
        if verdict == "same":
            raise _NoWrite
        data["sources"].pop(key, None)
        if new:
            data["sources"][rel] = {"note": new, "name": name or rel.rsplit("/", 1)[-1], "at": int(time.time())}
    update_side(change, root)
    if out["status"] == "applied":
        _notify()
    return out


def set_any(path: str, note: str, base: Optional[str], root: str = "") -> dict:
    """按文章路径写：认出存法再写。返回 {"status", "note", "target"}。"""
    loc = locate(path, root)
    if loc[0] == "file":
        got = set_file(loc[1], note, base, root)
        got["target"] = {"kind": "file", "path": loc[1]}
        return got
    got = set_item(loc[1], loc[2], note, base, root)
    got["target"] = {"kind": "item", "folder": loc[1], "id": loc[2]}
    return got


# ---------------------------------------------------------------- 列表上的小图标

def noted_paths(root: str = "") -> set[str]:
    """有备注的单集、旧信息文章的所有文件（相对 Spark/，NFC）。旁路文件里没有条目记录就不扫目录。"""
    data = read_side(root)
    if not any(_is_note_rec(v) for v in data["items"].values()):
        return set()
    spark = _spark(root)
    by_folder: dict[str, set[str]] = {}
    for item_id, rec in data["items"].items():
        if _is_note_rec(rec) and norm(rec["note"]):
            by_folder.setdefault(_nfc(str(rec.get("folder") or "")), set()).add(item_id)
    out: set[str] = set()
    for folder_rel, ids in by_folder.items():
        # 记录里的文件夹没了（改名、搬走）就找不到条目；不猜
        folder = os.path.join(spark, *folder_rel.split("/")) if folder_rel else ""
        if not folder or not os.path.isdir(folder):
            continue
        try:
            found = catalog.scan(folder, spark, broken_ok=True)
        except (OSError, core_manifest.ManifestCorrupt):
            continue
        for it in found.items:
            if it.id in ids and _item_rec(data, folder_rel, it.id, root):
                out.update(_nfc(f"{folder_rel}/{r}") for r in it.files.values())
    return out


def annotate_items(rows: list, root: str = "") -> None:
    """/api/items 的行：id 是相对 Spark/ 的文件路径。旁路文件里有备注的单集行加 note: true（没有备注不加这个键）。"""
    noted = noted_paths(root)
    if not noted:
        return
    for r in rows:
        if isinstance(r, dict) and _nfc(str(r.get("id") or "")) in noted:
            r["note"] = True


def source_noted(root: str = "") -> set[str]:
    """有备注的信息源、节目文件夹（相对 Spark/，NFC）。路径对不上、全库只有一个同名文件夹的也算。"""
    data = read_side(root)
    keys = {_nfc(k) for k, v in data["sources"].items() if _is_note_rec(v) and norm(v["note"])}
    if not keys:
        return set()
    spark = _spark(root)
    out = {k for k in keys if _folder_exists(spark, k)}
    gone = [k for k in keys if k not in out]
    if gone:
        names: dict[str, list[str]] = {}
        for rel, _p in catalog.folders(spark):
            names.setdefault(_nfc(rel).rsplit("/", 1)[-1], []).append(_nfc(rel))
        for k in gone:
            same = names.get(k.rsplit("/", 1)[-1]) or []
            if len(same) == 1 and sum(1 for g in gone if g.rsplit("/", 1)[-1] == k.rsplit("/", 1)[-1]) == 1:
                out.add(same[0])
    return out


# ---------------------------------------------------------------- 搬家、合并时跟着走（迁移工具用）

def _merge_notes(old: str, new: str) -> str:
    old, new = norm(old), norm(new)
    if not old or old == new:
        return new
    if not new:
        return old
    return norm(f"{new}（另一处：{old}）")[:MAX_LEN]


def move_item_records(moves: list[tuple[str, str, str, str]], root: str = "",
                      skipped: Optional[list] = None) -> int:
    """moves：[(旧条目 id, 旧文件夹, 新条目 id, 新文件夹)]。把旁路文件里旧记录并到新键上：
    新键没有就直接搬；两边都有备注就合成一句（新的在前，另一句标「另一处」）；旧记录删掉。返回动了几条。可以重跑。
    新键上的记录属于另一个还在的文件夹（id 撞了）：这条不动，旧记录留着，move 加进 skipped（给了才记）。"""
    n = 0

    def change(data: dict):
        nonlocal n
        n = 0
        if skipped is not None:
            skipped.clear()
        for old_id, old_folder, new_id, new_folder in moves:
            rec = _item_rec(data, _clean_rel(old_folder), old_id, root)      # 别的文件夹的同编号记录不动
            if rec is None:
                continue
            cur = data["items"].get(new_id) if new_id != old_id else None
            if _is_note_rec(cur) and _item_rec(data, _clean_rel(new_folder), new_id, root) is None:
                if skipped is not None:
                    skipped.append((old_id, old_folder, new_id, new_folder))
                continue                                                       # 新键是别的文件夹的备注，不并
            text = _merge_notes(rec["note"], cur["note"] if _is_note_rec(cur) else "")
            if new_id != old_id:
                del data["items"][old_id]
            data["items"][new_id] = {"folder": _nfc(new_folder), "note": text,
                                     "at": int(rec.get("at") or time.time())}
            n += 1
    data = read_side(root)
    if moves and any(_item_rec(data, _clean_rel(m[1]), m[0], root) for m in moves):
        update_side(change, root)
    return n


def move_source_records(moves: list[tuple[str, str]], root: str = "") -> int:
    """moves：[(旧文件夹, 新文件夹)]（相对 Spark/）。信息源记录的键跟着换；两边都有备注就合成一句。"""
    n = 0

    def change(data: dict):
        nonlocal n
        for old, new in moves:
            old, new = _nfc(old), _nfc(new)
            rec = data["sources"].get(old)
            if not _is_note_rec(rec) or old == new:
                continue
            cur = data["sources"].get(new)
            text = _merge_notes(rec["note"], cur["note"] if _is_note_rec(cur) else "")
            data["sources"][new] = {"note": text, "name": (cur or rec).get("name") or new.rsplit("/", 1)[-1],
                                    "at": int(rec.get("at") or time.time())}
            del data["sources"][old]
            n += 1
    data = read_side(root)
    if moves and any(_nfc(m[0]) in {_nfc(k) for k in data["sources"]} for m in moves):
        update_side(change, root)
    return n


def take_item_note(item_id: str, root: str = "", folder: str = "") -> str:
    """旁路文件里这个条目的备注，同时删掉那条记录（旧写法的信息文章转成带文件头的写法时，备注搬进文件）。没有返回空串。"""
    got = {"note": ""}

    def change(data: dict):
        rec = _item_rec(data, _clean_rel(folder), item_id, root)
        if rec is not None:           # 记录属于别的文件夹（编号撞了）：不动
            data["items"].pop(item_id, None)
            got["note"] = norm(rec["note"])
    if _item_rec(read_side(root), _clean_rel(folder), item_id, root) is not None:
        update_side(change, root)
    return got["note"]


def peek_item_note(item_id: str, root: str = "", folder: str = "") -> str:
    rec = _item_rec(read_side(root), _clean_rel(folder), item_id, root)
    return norm(rec["note"]) if rec else ""
