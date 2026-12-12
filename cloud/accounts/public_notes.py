"""公共文章上的划线、批注、读后感，和「N 人划过」（v0.7 批 7a，docs/云端规格/v0.7-社交与数据主权.md 第三节）。

- 文章是 Markdown 文字，位置用骨架文本里的下标（cloud/public/skeleton.py）。文章更新后读取时重新定位，不回写。
- 「N 人划过」：这一段被几个别的账号划过（不含请求人，同一账号只算一人），只返回人数 ≥ 2 的区间，
  区间附文章自己的原文片段，不带任何人选中的原文，不带账号信息。
- 公开的只有批注和读后感；划线永远私有。别人看到的是昵称，没有账号 id、邮箱。
"""

from __future__ import annotations

import hashlib
import sqlite3
import unicodedata
from typing import Optional

from cloud.accounts.common import invisible_char, new_id, now as _now
from cloud.db.connection import transaction
from cloud.public import skeleton as sk

QUOTE_MAX = 500
BEFORE_KEEP = 40
NOTE_MAX = 2000
REFLECTION_MAX = 10000
PER_DOC_MAX = 200              # 每人每篇的划线加批注
PER_ACCOUNT_MAX = 20000
OTHERS_MAX = 100
MINE_PAGE = 50
MIN_PEOPLE = 2                 # 别的账号至少几个，才显示人数

KINDS = ("highlight", "note", "reflection")


class NoteError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _bad(code: str, message: str) -> NoteError:
    return NoteError(400, code, message)


def clean_text(raw, limit: int, what: str) -> str:
    """批注、读后感的话：纯文本，去首尾空白，不许控制字符（换行和制表符除外）和看不见的字符。"""
    if not isinstance(raw, str):
        raise _bad("bad_request", f"{what}要是文字")
    text = unicodedata.normalize("NFC", raw).strip()
    if not text:
        raise _bad("bad_request", f"{what}不能是空的")
    if len(text) > limit:
        raise _bad("text_too_long", f"{what}最多 {limit} 个字")
    for c in text:
        if c in "\n\t":
            continue
        if unicodedata.category(c)[0] == "C" or invisible_char(c):
            raise _bad("bad_request", f"{what}里有不能用的字符")
    return text


def _quote(raw) -> str:
    if not isinstance(raw, str):
        raise _bad("bad_request", "请选中一段原文")
    q = unicodedata.normalize("NFC", raw).strip()
    if len(q) > QUOTE_MAX:
        raise _bad("quote_too_long", f"一次最多选 {QUOTE_MAX} 个字")
    return q


# ------------------------------------------------------------------ 文章骨架（按 路径+sha 缓存）

_CACHE: dict = {}
_CACHE_MAX = 64


def skeleton_of(path: str, sha: str, md: str) -> tuple[sk.Skeleton, str]:
    key = (path, sha)
    hit = _CACHE.get(key)
    if hit is None:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)))
        s = sk.build(md)
        hit = _CACHE[key] = (s, hashlib.sha256(s.text.encode("utf-8")).hexdigest())
    return hit


# ------------------------------------------------------------------ 写

def _row(conn: sqlite3.Connection, account_id: str, note_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM public_notes WHERE id = ? AND account_id = ?",
                       (note_id if isinstance(note_id, str) else "", account_id)).fetchone()
    if row is None:
        raise NoteError(404, "not_found", "没有这条笔记")
    return row


def _mine_dict(r: sqlite3.Row, stale: bool = False) -> dict:
    return {"id": r["id"], "kind": r["kind"], "quote": r["quote"], "start": r["start"], "end": r["end"],
            "text": r["text"], "visibility": r["visibility"], "stale": stale, "updated_at": int(r["updated_at"])}


def create(conn: sqlite3.Connection, account_id: str, path: str, sha: str, md: str, kind, *, quote=None,
           before: str = "", text=None, now: Optional[int] = None) -> dict:
    if kind not in KINDS:
        raise _bad("bad_request", "笔记种类只能是 highlight、note、reflection")
    t = _now(now)
    if kind == "reflection":
        body = clean_text(text, REFLECTION_MAX, "读后感")
        try:
            with transaction(conn):
                _check_total(conn, account_id)
                note_id = new_id()
                conn.execute("INSERT INTO public_notes (id, account_id, path, kind, doc_sha, text, created_at, updated_at)"
                             " VALUES (?, ?, ?, 'reflection', ?, ?, ?, ?)", (note_id, account_id, path, sha, body, t, t))
        except sqlite3.IntegrityError:
            raise NoteError(409, "reflection_exists", "这篇已经有你的读后感了，请直接修改") from None
        return _mine_dict(_row(conn, account_id, note_id))
    q = _quote(quote)
    body = "" if kind == "highlight" else clean_text(text, NOTE_MAX, "批注")
    s, _ = skeleton_of(path, sha, md)
    try:
        start, end = sk.locate(s.text, q, before if isinstance(before, str) else "")
    except sk.TooShort:
        raise _bad("quote_too_short", "选的字太少了") from None
    except sk.NotFound:
        raise _bad("quote_not_found", "在文章里找不到你选的这段") from None
    except sk.Ambiguous:
        raise _bad("ambiguous_quote", "这句在文章里出现多次，请多选几个字") from None
    keep = sk.fold(before)[-BEFORE_KEEP:] if isinstance(before, str) else ""
    with transaction(conn):
        if kind == "highlight":
            old = conn.execute("SELECT id FROM public_notes WHERE account_id = ? AND path = ? AND kind = 'highlight'"
                               " AND start = ? AND \"end\" = ?", (account_id, path, start, end)).fetchone()
            if old is not None:                                   # 同一段再划一次：什么都不加
                return _mine_dict(_row(conn, account_id, old["id"]))
        n = conn.execute("SELECT COUNT(*) FROM public_notes WHERE account_id = ? AND path = ? AND kind <> 'reflection'",
                         (account_id, path)).fetchone()[0]
        if n >= PER_DOC_MAX:
            raise NoteError(409, "too_many_notes", f"这篇文章上的划线和批注已经 {PER_DOC_MAX} 条了")
        _check_total(conn, account_id)
        note_id = new_id()
        conn.execute("INSERT INTO public_notes (id, account_id, path, kind, quote, before, start, \"end\", doc_sha, text,"
                     " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (note_id, account_id, path, kind, q, keep, start, end, sha, body, t, t))
    return _mine_dict(_row(conn, account_id, note_id))


def replace_highlights(conn: sqlite3.Connection, account_id: str, path: str, sha: str, md: str, items,
                       now: Optional[int] = None) -> dict:
    """个人版连接（v0.8 8a）：用这份划线整篇替换这个账号在这篇文章上的划线。只动 kind=highlight 的行。
    返回 {"kept", "added", "removed", "skipped": [{"index", "code"}]}。定位不了的条目进 skipped，不让整个请求失败。"""
    if not isinstance(items, list):
        raise _bad("bad_request", "highlights 要是列表")
    if len(items) > PER_DOC_MAX:
        raise NoteError(400, "too_many_notes", f"一篇最多 {PER_DOC_MAX} 条划线")
    t = _now(now)
    s, _ = skeleton_of(path, sha, md)
    wanted: dict[tuple[int, int], tuple[str, str]] = {}
    skipped = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            skipped.append({"index": i, "code": "bad_request"})
            continue
        try:
            q = _quote(it.get("quote"))
            before = it.get("before") if isinstance(it.get("before"), str) else ""
            start, end = sk.locate(s.text, q, before)
        except NoteError as e:
            skipped.append({"index": i, "code": e.code})
            continue
        except sk.TooShort:
            skipped.append({"index": i, "code": "quote_too_short"})
            continue
        except sk.NotFound:
            skipped.append({"index": i, "code": "quote_not_found"})
            continue
        except sk.Ambiguous:
            skipped.append({"index": i, "code": "ambiguous_quote"})
            continue
        wanted.setdefault((start, end), (q, sk.fold(before)[-BEFORE_KEEP:]))
    kept = added = removed = 0
    with transaction(conn):
        have = {(r["start"], r["end"]): r["id"] for r in conn.execute(
            "SELECT id, start, \"end\" FROM public_notes WHERE account_id = ? AND path = ? AND kind = 'highlight'",
            (account_id, path))}
        others = conn.execute("SELECT COUNT(*) FROM public_notes WHERE account_id = ? AND path = ? AND kind = 'note'",
                              (account_id, path)).fetchone()[0]
        if len(wanted) + others > PER_DOC_MAX:
            raise NoteError(409, "too_many_notes", f"这篇文章上的划线和批注已经超过 {PER_DOC_MAX} 条")
        for span, note_id in have.items():
            if span in wanted:
                kept += 1
            else:
                conn.execute("DELETE FROM public_notes WHERE id = ? AND account_id = ? AND path = ? AND kind = 'highlight'",
                             (note_id, account_id, path))
                removed += 1
        fresh = [span for span in wanted if span not in have]
        if fresh:
            _check_total(conn, account_id)
            if conn.execute("SELECT COUNT(*) FROM public_notes WHERE account_id = ?", (account_id,)).fetchone()[0] + len(fresh) > PER_ACCOUNT_MAX:
                raise NoteError(409, "too_many_notes", "笔记太多了，先删一些")
        for span in fresh:
            q, keep = wanted[span]
            conn.execute("INSERT INTO public_notes (id, account_id, path, kind, quote, before, start, \"end\", doc_sha,"
                         " text, created_at, updated_at) VALUES (?, ?, ?, 'highlight', ?, ?, ?, ?, ?, '', ?, ?)",
                         (new_id(), account_id, path, q, keep, span[0], span[1], sha, t, t))
            added += 1
    return {"kept": kept, "added": added, "removed": removed, "skipped": skipped}


def _check_total(conn: sqlite3.Connection, account_id: str) -> None:
    if conn.execute("SELECT COUNT(*) FROM public_notes WHERE account_id = ?", (account_id,)).fetchone()[0] >= PER_ACCOUNT_MAX:
        raise NoteError(409, "too_many_notes", "笔记太多了，先删一些")


def update(conn: sqlite3.Connection, account_id: str, note_id, *, text=None, visibility=None,
           now: Optional[int] = None) -> dict:
    t = _now(now)
    with transaction(conn):
        row = _row(conn, account_id, note_id)
        sets, args = [], []
        if text is not None:
            if row["kind"] == "highlight":
                raise _bad("bad_request", "划线没有文字可改")
            sets.append("text = ?")
            args.append(clean_text(text, REFLECTION_MAX if row["kind"] == "reflection" else NOTE_MAX,
                                   "读后感" if row["kind"] == "reflection" else "批注"))
        if visibility is not None:
            if visibility not in ("private", "public"):
                raise _bad("bad_request", "可见范围只能是 private 或 public")
            if visibility == "public":
                if row["kind"] == "highlight":
                    raise NoteError(409, "highlight_stays_private", "划线不能公开，它只会以人数出现")
                nick = conn.execute("SELECT nickname FROM accounts WHERE id = ?", (account_id,)).fetchone()
                if nick is None or nick["nickname"] is None:
                    raise NoteError(403, "nickname_required", "公开前先在设置里填昵称")
            if visibility != row["visibility"]:
                sets.append("visibility = ?")
                args.append(visibility)
                sets.append("published_at = ?")
                args.append(t if visibility == "public" else None)
        if not sets:
            raise _bad("bad_request", "没有要改的内容")
        sets.append("updated_at = ?")
        args.append(t)
        conn.execute(f"UPDATE public_notes SET {', '.join(sets)} WHERE id = ?", (*args, note_id))
    return _mine_dict(_row(conn, account_id, note_id))


def delete(conn: sqlite3.Connection, account_id: str, note_id) -> None:
    with transaction(conn):
        _row(conn, account_id, note_id)
        conn.execute("DELETE FROM public_notes WHERE id = ?", (note_id,))


def set_counting(conn: sqlite3.Connection, account_id: str, enabled: bool) -> None:
    with transaction(conn):
        conn.execute("UPDATE accounts SET count_highlights = ? WHERE id = ?", (1 if enabled else 0, account_id))


def counting(conn: sqlite3.Connection, account_id: str) -> bool:
    row = conn.execute("SELECT count_highlights FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return bool(row and row["count_highlights"])


# ------------------------------------------------------------------ 读

def _place(s: sk.Skeleton, row: sqlite3.Row, sha: str) -> Optional[tuple[int, int]]:
    """这条笔记现在在骨架里的位置；找不到（原文已变）返回 None。"""
    if row["start"] is None:
        return None
    start, end = int(row["start"]), int(row["end"])
    if row["doc_sha"] == sha and s.text[start:end] == sk.fold(row["quote"]):
        return start, end
    return sk.relocate(s.text, row["quote"], row["before"], start)


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def people_segments(per_account: dict[str, list[tuple[int, int]]], min_people: int = MIN_PEOPLE) -> list[tuple[int, int, int]]:
    """每个账号先把自己的区间合并（同一账号只算一人），再扫一遍数人。返回 [(start, end, people)]，只含人数 ≥ min_people 的。"""
    events: list[tuple[int, int]] = []
    for spans in per_account.values():
        for a, b in _merge(spans):
            events.append((a, 1))
            events.append((b, -1))
    events.sort()
    out: list[tuple[int, int, int]] = []
    count, last = 0, 0
    i = 0
    while i < len(events):
        pos = events[i][0]
        if count >= min_people and pos > last:
            if out and out[-1][1] == last and out[-1][2] == count:
                out[-1] = (out[-1][0], pos, count)
            else:
                out.append((last, pos, count))
        while i < len(events) and events[i][0] == pos:
            count += events[i][1]
            i += 1
        last = pos
    return out


def view(conn: sqlite3.Connection, account_id: str, path: str, sha: str, md: str) -> dict:
    s, skel_sha = skeleton_of(path, sha, md)
    rows = conn.execute("SELECT n.*, a.nickname, a.status, a.count_highlights FROM public_notes n"
                        " JOIN accounts a ON a.id = n.account_id WHERE n.path = ? AND n.kind <> 'reflection'"
                        " ORDER BY n.updated_at DESC, n.id", (path,)).fetchall()
    refl = conn.execute("SELECT n.*, a.nickname, a.status FROM public_notes n JOIN accounts a ON a.id = n.account_id"
                        " WHERE n.path = ? AND n.kind = 'reflection' ORDER BY n.updated_at DESC, n.id", (path,)).fetchall()
    mine, others, spans = [], [], {}
    for r in rows:
        pos = _place(s, r, sha)
        if r["account_id"] == account_id:
            mine.append({**_mine_dict(r, stale=pos is None), "start": pos[0] if pos else None, "end": pos[1] if pos else None})
            continue
        if pos is None:
            continue
        if r["count_highlights"] == 1:
            spans.setdefault(r["account_id"], []).append(pos)
        if r["kind"] == "note" and r["visibility"] == "public" and r["status"] == "active" and r["nickname"]:
            others.append({"id": r["id"], "nickname": r["nickname"], "kind": "note", "quote": r["quote"],
                           "start": pos[0], "end": pos[1], "text": r["text"], "published_at": int(r["published_at"] or 0)})
    for r in refl:
        if r["account_id"] == account_id:
            mine.append(_mine_dict(r))
        elif r["visibility"] == "public" and r["status"] == "active" and r["nickname"]:
            others.append({"id": r["id"], "nickname": r["nickname"], "kind": "reflection", "quote": "", "start": None,
                           "end": None, "text": r["text"], "published_at": int(r["published_at"] or 0)})
    others.sort(key=lambda x: (-x["published_at"], x["id"]))
    people = [{"start": a, "end": b, "people": n, "text": s.snippet(a, b)} for a, b, n in people_segments(spans)]
    mine.sort(key=lambda x: (-x["updated_at"], x["id"]))
    return {"sha": sha, "skeleton": {"length": len(s.text), "sha": skel_sha}, "people": people, "mine": mine,
            "others": others[:OTHERS_MAX]}


def mine_page(conn: sqlite3.Connection, account_id: str, cursor: Optional[str] = None) -> dict:
    """我所有的笔记，最近的在前。游标 "<updated_at>:<id>"，给下一页用。"""
    sql = ("SELECT id, path, kind, quote, text, visibility, updated_at FROM public_notes WHERE account_id = ?")
    args: list = [account_id]
    if cursor:
        try:
            ts, last = cursor.split(":", 1)
            args += [int(ts), last]
        except ValueError:
            raise _bad("bad_request", "游标不对") from None
        sql += " AND (updated_at, id) < (?, ?)"
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    rows = conn.execute(sql, (*args, MINE_PAGE + 1)).fetchall()
    more = len(rows) > MINE_PAGE
    rows = rows[:MINE_PAGE]
    items = [{"id": r["id"], "path": r["path"], "kind": r["kind"], "quote": r["quote"], "text": r["text"],
              "visibility": r["visibility"], "updated_at": int(r["updated_at"])} for r in rows]
    nxt = f"{rows[-1]['updated_at']}:{rows[-1]['id']}" if more and rows else None
    return {"entries": items, "next": nxt}
