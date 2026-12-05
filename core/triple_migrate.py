"""旧的「一篇存三份」信息文章（<订阅>/notes、transcripts、speech）合成剪藏写法的一个文件。只是纯函数，不碰文件。

旧写法（apps/summit/tracking 早先按播客单集写的）：
    notes/YYYYMMDD 标题.md        单集笔记：文件头（节目、播出、嘉宾、话题、链接），「# 标题」、时间行，
                                  「> 一句话」「### 本期要点」「### 分段」……，末尾「---」和一行指向另两份的链接
    transcripts/YYYYMMDD_标题.md  原文全文：「# 标题」、说明行，「## 文字记录」下面是正文
    speech/YYYYMMDD_标题.md       中英对照（可以没有）：「# 标题」、说明行，「## 演讲稿」下面是正文

新写法（同 core/clip_compose.render）：
    文件头 title、source、url（notes 的「链接」）、published（时间行，认不出用「播出」）、clipped（收录时间）、
    tags（.tags.json 里这一期记着的正式标签，没有就不写）、tldr（「> 」那句一句话），原有的星标、置顶、稍后再读放最后；
    「# 标题」原样，「- 来源：<订阅>」，notes 的时间行原样；
    「## 摘要」：notes 的摘要部分，一句话那行去掉「> 」，「### 本期要点」改成「### 要点」，别的一字不动；
                 末尾「---」和指向旧文件的链接行不要（旧文件挪走了）；
    「## 正文」：有 speech 用 speech 的正文，没有用 transcripts 的；说明行不要；
    「[阅读原文](网址)」；后面是以前的划线、读后感、批注定义。

笔记（划线 ==…==、批注号和批注定义 [^note-N]、读后感、%% 注释、星标、稍后再读）：
- 摘要、标题、时间行、选中的正文原样搬过去，上面的笔记跟着走；
- 没选中的那份正文（有 speech 时的 transcripts）里的划线：同样的字在新正文里只出现一次就原处划上，一次都没有
  放进「## 以前的划线」，出现不止一次算搬不准；
- 说明行上的划线放进「## 以前的划线」；
- 几份的批注号撞了：后面的那份换成没用过的号（号和定义一起换）；
- 搬不准（不要的部分里有 %% 注释或没挂在划线上的批注号、几份都有读后感、稍后再读的值不一样、
  文件头或文末链接行上有笔记、认不出的小节……）：整篇不转，记「要人看」。

merge 不按时钟做任何取舍。verify 是写入前逐篇核对，不过就别写（tools/merge_a16z_triples.py）。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Optional

from core import annotations, clip_compose, doctime, feed_migrate

NOTES, TRANSCRIPTS, SPEECH = "notes", "transcripts", "speech"
SUBDIRS = (NOTES, TRANSCRIPTS, SPEECH)
MAIN_HEADING = {TRANSCRIPTS: "## 文字记录", SPEECH: "## 演讲稿"}
POINTS_OLD, POINTS_NEW = "### 本期要点", "### 要点"
FLAG_KEYS = ("starred:", "pinned:", "later:")
NOTE_KEYS = ("节目", "播出", "嘉宾", "话题", "链接", "时长")    # notes 文件头里认得的键（别的键算认不出）
_FOOTER_RE = re.compile(r"^\[(?:整理稿|完整文字记录)\]\(")
_REF_RE = re.compile(r"\[\^note-(\d+)\]")
_ANY_NOTE_RE = re.compile(r"==|\[\^|%%")

REVIEW = "要人看"


class Review(Exception):
    """搬不准：整篇不转。"""


def plain(s: str) -> str:
    return feed_migrate.plain(s)


def has_note_marks(s: str) -> bool:
    """这段字里有没有笔记的痕迹：划线、任何「[^」、%% 注释。"""
    return bool(_ANY_NOTE_RE.search(s))


# ---------------------------------------------------------------- 拆开旧的三份

@dataclass
class Tail:
    """正文（或摘要）后面那几节：以前的划线的行、读后感、批注定义。"""
    carried: list[str] = field(default_factory=list)
    reflection: str = ""
    defs: dict[int, str] = field(default_factory=dict)


def _check_text(text: str, what: str) -> None:
    if text.startswith("﻿"):
        raise Review(f"{what}：文件开头有 BOM")
    if "\r" in text:
        raise Review(f"{what}：CRLF 换行")


def _flags(front: list[str], what: str, allowed: tuple = ()) -> list[str]:
    """文件头里的星标、置顶、稍后再读几行（原样）。allowed：别的认得的键；其余的键算认不出。"""
    out = []
    for ln in front[1:-1]:
        if ln.startswith(FLAG_KEYS):
            out.append(ln)
            continue
        key = ln.split(":", 1)[0].strip()
        if not ln.strip() or key in allowed:
            continue
        raise Review(f"{what}：文件头里有认不出的一行「{ln}」")
    return out


def split_tail(lines: list[str], what: str) -> tuple[list[str], Tail]:
    """lines 是主体后面的行。主体到第一个「## 」行或第一条批注定义为止；后面只认「## 以前的划线」「## 读后感」
    （各一次）和批注定义。返回 (主体的行, Tail)。认不出的小节、以前的划线里认不出的行都算要人看。"""
    cut = len(lines)
    for i, ln in enumerate(lines):
        if ln.startswith("## ") or annotations.NOTE_DEF_RE.match(ln):
            cut = i
            break
    tail = Tail()
    section = ""
    seen: set[str] = set()
    refl: list[str] = []
    for ln in lines[cut:]:
        if ln.startswith("## "):
            if ln.rstrip() == annotations.CARRIED_HEADING:
                section = "carried"
            elif annotations.REFLECTION_HEAD_RE.match(ln):
                section = "reflection"
            else:
                raise Review(f"{what}：后面有认不出的小节「{ln.strip()}」")
            if section in seen:
                raise Review(f"{what}：「{ln.strip()}」出现了不止一次")
            seen.add(section)
            continue
        m = annotations.NOTE_DEF_RE.match(ln)
        if m:
            n = int(m.group(1))
            if n in tail.defs:
                raise Review(f"{what}：批注定义 [^note-{n}] 出现了不止一次")
            tail.defs[n] = m.group(2).strip()
            section = "defs"
            continue
        if section == "reflection":
            refl.append(ln)
        elif section == "carried":
            s = ln.strip()
            if not s or s == "重新生成后原文里找不到这几处了，批注还在。":
                continue
            if s.startswith("- ") and annotations.MARK_RE.search(s):
                tail.carried.append(ln)
                continue
            raise Review(f"{what}：「以前的划线」里有认不出的一行「{s}」")
        elif ln.strip():
            raise Review(f"{what}：批注定义中间夹着别的字「{ln.strip()}」")
    tail.reflection = "\n".join(ln[1:] if ln.startswith(("\\#", "\\[^")) else ln for ln in refl).strip()
    return lines[:cut], tail


def _trim_blank(lines: list[str]) -> list[str]:
    a, b = 0, len(lines)
    while a < b and not lines[a].strip():
        a += 1
    while b > a and not lines[b - 1].strip():
        b -= 1
    return lines[a:b]


@dataclass
class Note:
    flags: list[str]
    fm: dict
    title_line: str
    header_items: list[str]
    summary: str            # 新的「## 摘要」正文（一句话去掉「> 」、要点小标题改过）
    tldr: str               # 一句话（原样，带笔记的话也带着）
    dropped: str            # 不要的部分（文件头、文末链接行），核对没有笔记用
    tail: Tail


def parse_note(text: str) -> Note:
    _check_text(text, "notes")
    front, body = doctime.split_front(text)
    if text.startswith("---\n") and not front:
        raise Review("notes：文件头没有结尾的 ---")
    flags = _flags(front, "notes", NOTE_KEYS)
    fm: dict = {}
    for ln in front[1:-1]:
        if ":" in ln and not ln.startswith(FLAG_KEYS):
            k, v = ln.split(":", 1)
            v = v.strip()
            if v.startswith(("\"", "[")):
                try:
                    v = json.loads(v)
                except ValueError:
                    pass
            fm[k.strip()] = v
    span = doctime.header_span(body)
    if span is None:
        raise Review("notes：正文开头不是「# 标题」")
    t, start, end = span
    main, tail = split_tail(body[end:], "notes")
    main = _trim_blank(main)
    footer: list[str] = []
    if main and _FOOTER_RE.match(main[-1]):
        k = len(main) - 2
        while k >= 0 and not main[k].strip():
            k -= 1
        if k >= 0 and main[k].strip() == "---":
            footer = main[k:]
            main = _trim_blank(main[:k])
    if not main:
        raise Review("notes：摘要是空的")
    tldr = ""
    if main[0].startswith("> "):
        tldr = main[0][2:]
        main = [tldr] + main[1:]
    if not tldr.strip():
        raise Review("notes：摘要第一行不是「> 一句话」")
    main = [POINTS_NEW if ln == POINTS_OLD else ln for ln in main]
    dropped = "\n".join(front + footer)
    return Note(flags=flags, fm=fm, title_line=body[t], header_items=body[start:end], summary="\n".join(main),
                tldr=tldr, dropped=dropped, tail=tail)


@dataclass
class Part:
    """transcripts / speech 的一份。"""
    flags: list[str]
    header: str             # 「## 文字记录」前面的（标题、说明行）：不要
    body: str               # 正文（两头的空行去掉）
    tail: Tail


def parse_part(text: str, kind: str) -> Part:
    _check_text(text, kind)
    front, lines = doctime.split_front(text)
    if text.startswith("---\n") and not front:
        raise Review(f"{kind}：文件头没有结尾的 ---")
    flags = _flags(front, kind)
    head = MAIN_HEADING[kind]
    h = next((i for i, ln in enumerate(lines) if ln.startswith("## ")), None)
    if h is None or lines[h].rstrip() != head:
        raise Review(f"{kind}：第一个「## 」小节不是「{head}」")
    main, tail = split_tail(lines[h + 1:], kind)
    body = "\n".join(main).strip()
    if not body:
        raise Review(f"{kind}：正文是空的")
    return Part(flags=flags, header="\n".join(front + lines[:h]), body=body, tail=tail)


# ---------------------------------------------------------------- 批注号换号

def renumber(texts: list[Optional[str]]) -> tuple[list[Optional[str]], list[dict[int, int]]]:
    """几份里的批注号撞了：后面的那份换成还没用过的号（批注号和定义一起换）。返回 (换过的几份, 每份的 {旧号: 新号})。"""
    used: set[int] = set()
    out, maps = [], []
    for t in texts:
        if t is None:
            out.append(None)
            maps.append({})
            continue
        ids = sorted({int(x) for x in _REF_RE.findall(t)})
        mp: dict[int, int] = {}
        nxt = max(used | set(ids) | {0}) + 1
        for i in ids:
            if i in used:
                mp[i] = nxt
                nxt += 1
        if mp:
            t = _REF_RE.sub(lambda m: f"[^note-{mp.get(int(m.group(1)), int(m.group(1)))}]", t)
        used |= {mp.get(i, i) for i in ids}
        out.append(t)
        maps.append(mp)
    return out, maps


# ---------------------------------------------------------------- 合成

def _norm_ws(s: str) -> str:
    return " ".join(_strip_notes(s).split())


def transcript_not_in_speech(tr_body: str, sp_body: str) -> tuple[int, int]:
    """transcripts 的段落有几段不在 speech 正文里（空白折叠、划线批注号不算后逐段找）。返回 (缺几段, 共几段)。"""
    hay = _norm_ws(sp_body)
    blocks = [_norm_ws(b) for b in clip_compose.markdown_blocks(tr_body)]
    blocks = [b for b in blocks if b]
    return sum(1 for b in blocks if b not in hay), len(blocks)



@dataclass
class Result:
    text: str
    title: str
    url: str
    body_from: str          # speech / transcripts
    moved_notes: int        # 搬了几处笔记（划线、批注定义、读后感、%% 注释、星标稍后再读的行）
    carried: int            # 放进「以前的划线」的有几条（含原来就在那一节的）
    trim: dict              # 修剪杂项：{"status", "dropped", "reason"}
    notes: list[str]        # 提示（不影响转）
    expect_summary: str
    sources: dict[str, str]  # 换号以后的三份（核对用）
    body_source: str        # 选中的那份正文（换号以后）


def _count_notes(text: str) -> int:
    return (len(annotations.MARK_RE.findall(text)) + len(annotations.note_defs(text))
            + (1 if annotations.reflection(text) else 0) + text.count("%%") // 2
            + (1 if annotations.is_starred(text) else 0) + (1 if annotations.later_value(text) else 0))


def _body_region(text: str) -> tuple[int, int]:
    a = text.index("\n## 正文\n\n") + len("\n## 正文\n\n")
    b = text.rindex("\n\n[阅读原文](")
    return a, b


def _occurrences(hay: str, needle: str) -> int:
    n, i = 0, hay.find(needle)
    while i >= 0:
        n += 1
        i = hay.find(needle, i + 1)
    return n


def _loose_refs(s: str) -> list[str]:
    """不挂在划线上的批注号（不要的部分里有就搬不准）。"""
    stripped = annotations.MARK_RE.sub("", s)
    return _REF_RE.findall(stripped)


def merge(note_text: str, transcript_text: str, speech_text: Optional[str], *, source: str,
          tags: Optional[list[str]] = None, trim: Optional[Callable[[str], dict]] = None) -> Result:
    """三份（speech 可以没有）合成一篇剪藏写法。搬不准抛 Review。
    tags：.tags.json 里这一期的正式标签（没有给 None）。trim：修剪正文杂项的函数（tools/clean_track_articles.plan）。"""
    (note_text, transcript_text, speech_text), _maps = renumber([note_text, transcript_text, speech_text])
    note = parse_note(note_text)
    tr = parse_part(transcript_text, TRANSCRIPTS)
    sp = parse_part(speech_text, SPEECH) if speech_text is not None else None
    used, other = (sp, tr) if sp else (tr, None)
    hints: list[str] = []

    url = note.fm.get("链接") if isinstance(note.fm.get("链接"), str) else ""
    if not url.strip():
        raise Review("notes：文件头里没有「链接」")
    if has_note_marks(url):
        raise Review("notes：链接上有笔记")
    title = plain(note.title_line[2:].strip())

    # 不要的部分：有 %% 注释或没挂在划线上的批注号就搬不准；文件头、文末链接行上的划线也搬不准
    if has_note_marks(note.dropped):
        raise Review("notes：文件头或文末链接行上有笔记")
    lost_regions = [(TRANSCRIPTS, tr.header), (SPEECH, sp.header if sp else "")]
    if other is not None:
        lost_regions.append((TRANSCRIPTS + " 正文", other.body))
    for what, s in lost_regions:
        if "%%" in s:
            raise Review(f"{what}：不要的部分里有 %% 注释")
        if _loose_refs(s):
            raise Review(f"{what}：不要的部分里有没挂在划线上的批注号")
    if sp is not None:
        missing, total = transcript_not_in_speech(tr.body, sp.body)
        if missing:
            url0 = note.fm.get("链接") if isinstance(note.fm.get("链接"), str) else ""
            video = "视频，" if re.search(r"(?:youtube\.com|youtu\.be)/", url0 or "") else ""
            raise Review(f"{video}整理稿和逐字记录不一致（transcripts 有 {missing}/{total} 段不在 speech 里），等用户定")
    reflections = [x.reflection for x in (note.tail, tr.tail, sp.tail if sp else Tail()) if x.reflection]
    if len(reflections) > 1:
        raise Review("几份都有读后感")
    flags: list[str] = []
    for ln in note.flags + tr.flags + (sp.flags if sp else []):
        key = ln.split(":", 1)[0]
        have = [f for f in flags if f.split(":", 1)[0] == key]
        if have and have[0].strip() != ln.strip():
            raise Review(f"几份的「{key}」不一样")
        if not have:
            flags.append(ln)

    # 时间
    pub = cap = None
    for ln in note.header_items:
        k = doctime.time_line_kind(ln)
        if k.startswith("pub") and pub is None:
            pub = doctime.parse(feed_migrate._value(ln))
        elif k.startswith("cap") and cap is None:
            cap = doctime.parse(feed_migrate._value(ln))
    if pub is None:
        pub = doctime.parse(note.fm.get("播出"))
        if pub is not None:
            hints.append("发布时间取自文件头的「播出」")
    if pub is None:
        hints.append("发布时间认不出，文件头不写 published")
    if cap is None:
        hints.append("收录时间认不出，文件头不写 clipped")

    fm = ["---", f"title: {clip_compose.yaml(title)}", f"source: {clip_compose.yaml(source)}",
          f"url: {clip_compose.yaml(url)}"]
    fm += feed_migrate._time_keys("published", "published_at", pub)
    fm += feed_migrate._time_keys("clipped", "clipped_at", cap)
    if tags:
        fm.append("tags: [" + ", ".join(clip_compose.yaml(t) for t in tags) + "]")
    fm.append(f"tldr: {clip_compose.yaml(plain(note.tldr))}")
    fm += flags
    fm.append("---")

    head = [note.title_line, "", f"- 来源：{source}"] + note.header_items
    text = "\n".join(fm + [""] + head + ["", "## 摘要", "", note.summary, "", "## 正文", "", used.body, "",
                                         f"[阅读原文]({url})", ""])

    # 没选中的那份正文、说明行上的划线
    missed: list[str] = []
    to_place: list[re.Match] = list(annotations.MARK_RE.finditer(other.body)) if other else []
    for m in to_place:
        want, refs = m.group(1), m.group(2)
        a, b = _body_region(text)
        region = text[a:b]
        src_n = _occurrences(plain(other.body), plain(want)) if other else 0
        dst_n = _occurrences(plain(region), plain(want))
        if dst_n == 0:
            missed.append(f"- =={want}=={refs}")
            continue
        if dst_n > 1 or src_n > 1:
            raise Review(f"transcripts 正文里的划线「{want[:30]}」在新正文里出现不止一次，搬不准")
        placed = annotations._place(text, want, refs, [(a, b)])
        if placed is None:
            raise Review(f"transcripts 正文里的划线「{want[:30]}」在新正文里找到了但划不上")
        text = placed
    for _what, s in lost_regions[:2]:
        for m in annotations.MARK_RE.finditer(s):
            missed.append(f"- =={m.group(1)}=={m.group(2)}")

    # 修剪正文开头结尾的站点杂项（同 tools/clean_track_articles）
    trim_info = {"status": "none", "dropped": [], "reason": ""}
    if trim is not None:
        p = trim(text)
        trim_info = {"status": p["status"], "dropped": [d["text"] for d in p.get("dropped") or []],
                     "reason": p.get("reason") or "", "kept_notes": len(p.get("kept_notes") or []),
                     "review": [r["text"] for r in p.get("review") or []]}
        if p["status"] == "change":
            text = p["new_text"]
        elif p["status"] in ("review", "misaligned", "skip"):
            hints.append(f"正文杂项没修剪（{p['status']}：{p.get('reason') or ''}）")

    # 后面几节：以前的划线、读后感、批注定义
    carried = note.tail.carried + tr.tail.carried + (sp.tail.carried if sp else []) + missed
    if carried:
        text = annotations.with_carried(text, carried)
    if reflections:
        text = annotations.with_reflection(text, reflections[0])
    defs = {}
    for t in (note.tail, tr.tail, sp.tail if sp else Tail()):
        defs.update(t.defs)
    if defs:
        text = text.rstrip("\n") + "\n\n" + "\n".join(f"[^note-{i}]: {d}" for i, d in sorted(defs.items())) + "\n"

    sources = {NOTES: note_text, TRANSCRIPTS: transcript_text}
    if speech_text is not None:
        sources[SPEECH] = speech_text
    moved = sum(_count_notes(s) for s in sources.values())
    return Result(text=text, title=title, url=url, body_from=SPEECH if sp else TRANSCRIPTS, moved_notes=moved,
                  carried=len(carried), trim=trim_info, notes=hints, expect_summary=note.summary,
                  sources=sources, body_source=used.body)


# ---------------------------------------------------------------- 写入前核对

def _marks(text: str) -> Counter:
    return Counter(m.group(0) for m in annotations.MARK_RE.finditer(text))


def _strip_notes(s: str) -> str:
    return _REF_RE.sub("", annotations.MARK_TEXT_RE.sub(r"\1", s))


def _items(text: str) -> Counter:
    return Counter((it["mark"], tuple(it["notes"])) for it in annotations.reading_note(text)["items"])


def body_blocks_ok(src_body: str, new_body: str, fix: Optional[Callable[[str, bool], str]] = None,
                   split: Optional[Callable[[str, bool], list]] = None,
                   skip: Optional[set] = None) -> list[str]:
    """正文核对：新正文的每一组（原文块 + 译文块）按先后对得上旧正文的一组（划线、批注号不算；原文块可以是
    整理过格式的 fix(原文块, 有译文)）。旧正文里没对上的组（修剪掉的）必须正好是 skip（修剪规则另算出来的组号），
    不能带笔记，而且只在正文的前三分之一或后三分之一。skip 是 None 时不许跳过任何组。返回没过的几条。"""
    if split is None:
        groups_old = [[b, []] for b in clip_compose.markdown_blocks(src_body)]
        groups_new = [[b, []] for b in clip_compose.markdown_blocks(new_body)]
    else:
        pair = clip_compose.cjk_share(clip_compose.without_translation(src_body)) < 0.1
        groups_old, groups_new = split(src_body, pair), split(new_body, pair)
    bad: list[str] = []
    skipped: set[int] = set()
    j = 0
    for k, (orig, trs) in enumerate(groups_new):
        while j < len(groups_old):
            o, ot = groups_old[j]
            cands = {_strip_notes(o)}
            if fix is not None:
                cands.add(_strip_notes(fix(o, bool(ot))))
            if _strip_notes(orig) in cands and [_strip_notes(x) for x in trs] == [_strip_notes(x) for x in ot]:
                break
            skipped.add(j)
            j += 1
        else:
            bad.append(f"新正文第 {k} 组在旧正文里对不上")
            return bad
        j += 1
    skipped |= set(range(j, len(groups_old)))
    want = skip or set()
    if skipped != want:
        bad.append(f"新正文少的组 {sorted(skipped)} 跟修剪规则算出的 {sorted(want)} 不一样")
    n = len(groups_old)
    for i in sorted(skipped):
        o, ot = groups_old[i]
        if has_note_marks(o + "\n".join(ot)):
            bad.append(f"正文第 {i} 组带笔记，新正文里没有")
        if n >= 3 and n // 3 <= i < n - n // 3:
            bad.append(f"正文第 {i} 组（共 {n} 组）在正文中间，新正文里没有")
    return bad


def expected_skip(res: "Result", split, drop) -> Optional[set]:
    """修剪规则（drop(原文块, 标题)，同 clean_track_articles.drop_set）在选中的旧正文上该去掉的组号；
    带笔记的组留着。修剪没生效（trim 状态不是 change）时是空集。"""
    if res.trim.get("status") != "change" or split is None or drop is None:
        return set()
    pair = clip_compose.cjk_share(clip_compose.without_translation(res.body_source)) < 0.1
    groups = split(res.body_source, pair)
    return {i for i in drop([g[0] for g in groups], res.title)
            if not has_note_marks(groups[i][0] + "\n".join(groups[i][1]))}


def verify(res: Result, fix=None, split=None, trim: Optional[Callable[[str], dict]] = None, drop=None) -> list[str]:
    """写入前逐篇核对。返回没过的几条，空表就是过了。"""
    new = res.text
    srcs = list(res.sources.values())
    bad: list[str] = []
    old_marks = sum((_marks(s) for s in srcs), Counter())
    if old_marks != _marks(new):
        lost, extra = old_marks - _marks(new), _marks(new) - old_marks
        bad.append(f"划线变了（少了 {sum(lost.values())} 处，多了 {sum(extra.values())} 处）")
    defs: dict[int, str] = {}
    n_defs = 0
    for s in srcs:
        d = annotations.note_defs(s)
        n_defs += len(d)
        defs.update(d)
    if defs != annotations.note_defs(new) or n_defs != len(defs):
        bad.append("批注定义变了")
    refl = [annotations.reflection(s) for s in srcs if annotations.reflection(s)]
    if (refl[0] if refl else "") != annotations.reflection(new):
        bad.append("读后感变了")
    if sum(s.count("%%") for s in srcs) != new.count("%%"):
        bad.append("%% 注释的数目变了")
    if any(annotations.is_starred(s) for s in srcs) != annotations.is_starred(new):
        bad.append("星标变了")
    later = next((annotations.later_value(s) for s in srcs if annotations.later_value(s)), "")
    if later != annotations.later_value(new):
        bad.append("稍后再读变了")
    old_items = sum((_items(s) for s in srcs), Counter())
    if old_items - _items(new):
        bad.append(f"读书笔记少了 {sum((old_items - _items(new)).values())} 条划线")
    if not feed_migrate.is_new_format(new):
        bad.append("不是剪藏写法（文件头、「## 正文」）")
    _head, summary = feed_migrate._new_parts(new)
    if summary.strip("\n") != res.expect_summary:
        bad.append("摘要跟 notes 的不一样")
    body = clip_compose.body_of(new)
    if not body:
        bad.append("正文是空的")
    bad += body_blocks_ok(res.body_source, body, fix, split, expected_skip(res, split, drop))
    fm = doctime.split_front(new)[0]
    if f"url: {clip_compose.yaml(res.url)}" not in fm or f"\n[阅读原文]({res.url})\n" not in new:
        bad.append("网址没写进文件头或文末")
    if trim is not None and res.trim.get("status") == "change" and trim(new)["status"] == "change":
        bad.append("修剪过的正文再修剪一次还会变")
    return bad
