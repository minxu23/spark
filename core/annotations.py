"""笔记：读的时候留下的划线、批注、读后感。

所有给人读的 Markdown（剪藏、整理稿、文字记录、信息跟进的原文、小结、会议资料、报告、复盘）
都用同一种写法，存在文件自己里面，Obsidian 里也看得到：

- 划线：==文字==
- 批注：划线后面跟脚注号「==文字==[^note-3]」，文末「[^note-3]: 批注」
- 读后感：文末「## 读后感」一节，放在批注脚注前面

哪些文件能做笔记只看 annotatable()：新加的资料类型只要是笔记库 Spark/ 或 output/ 下的 Markdown，
自动就能划线、批注、写读后感，不用逐类开。手机端 DocEdit.annotatable 是同一条规则。
阅读页（apps/read）、复盘（core/review.py）、手机发回来的改动（core/remote_tasks.py）都走这里。
"""
from __future__ import annotations

import os
import re
import threading

from core import layout, vault

NOTE_DEF_RE = re.compile(r"^\[\^note-(\d+)\]:[ \t]?(.*)$", re.M)

# ---- 划线的写法，全库只在这里定义一次（手机 MarkRule.swift 是同一条）：
# 「==」+ 内容 +「==」。内容不换行、不含连着的「==」、不以「=」开头或结尾，可以有单个「=」（「Gemini = 沟通」）；
# 两头的「==」外面不能再紧挨「=」，所以「====x====」「==x===」都不算划线。
MARK_INNER = r"[^=\n](?:=?[^=\n])*"
MARK_PATTERN = rf"(?<!=)==({MARK_INNER})==(?!=)"
MARK_TEXT_RE = re.compile(MARK_PATTERN)                                   # 第 1 组：划的字
MARK_RE = re.compile(MARK_PATTERN + r"((?:\[\^note-\d+\])*)")             # 第 2 组：后面跟着的批注号
_TRIM_CHARS = "= \t\r\n　 "   # 选区两头要去掉的：等号和紧挨的空白（同 MarkRule.trimChars）


def mark_spans(text: str) -> list[tuple[int, int, int, int]]:
    """每处划线的 (起, 止, 内容起, 内容止)。"""
    return [(m.start(), m.end(), m.start(1), m.end(1)) for m in MARK_TEXT_RE.finditer(text)]


def trim_selection(s: str) -> str:
    """选中的字两头的「=」和紧挨的空白去掉（同 MarkRule.trimmed）。"""
    return s.strip(_TRIM_CHARS)


def in_mark(text: str, a: int, b: int) -> bool:
    """text[a:b] 整个落在某一处划线的内容里。"""
    return any(ia <= a and b <= ib for _, _, ia, ib in mark_spans(text))


def grow_selection(text: str, a: int, b: int, spans=None) -> tuple[int, int] | None:
    """划线前把选区扩好（add_mark 和网页批注共用，同手机 MarkRule.wrap 里的那一段）：
    碰到（重叠或紧挨着）的已有划线并进来；外面紧挨着一个字面的「=」（「ROI=收益」只选「收益」）时，
    把这个「=」和它外面一个字一起包进来，扩完再并一次，直到外面不再紧挨「=」。
    「=」在行首行尾、连着两个以上（又不属于已有划线）的扩不了，返回 None。"""
    spans = mark_spans(text) if spans is None else spans
    grown = True
    while grown:
        grown, moved = False, True
        while moved:
            moved = False
            for s, e, _, _ in spans:
                if s <= b and a <= e and (s < a or e > b):
                    a, b, moved = min(a, s), max(b, e), True
        if a > 0 and text[a - 1] == "=":
            if a < 2 or text[a - 2] in "=\n":
                return None
            a, grown = a - 2, True
        if b < len(text) and text[b] == "=":
            if b + 1 >= len(text) or text[b + 1] in "=\n":
                return None
            b, grown = b + 2, True
    return a, b


def add_mark(text: str, a: int, b: int) -> str | None:
    """把 text[a:b] 划上，返回新文字；不用改（已经整个在一处划线里、去掉两头的等号后是空的、
    外面紧挨的「=」扩不了）就返回 None，文字不变。同手机 MarkRule.wrap，两边用同一张用例表核对：
    - 两头的「=」和紧挨的空白先去掉；
    - 碰到（重叠或紧挨着）的已有划线并成一处，中间原来的「==」去掉；
    - 外面紧挨着一个字面的「=」时往外扩，把「=」和它外面一个字包进来（「=」在行首行尾、连着两个以上的不划）；
    - 跨了几行的，每行各划一处（划线不能跨行）。
    任何顺序划几次都不会出现「===」。"""
    while a < b and text[a] in _TRIM_CHARS:
        a += 1
    while b > a and text[b - 1] in _TRIM_CHARS:
        b -= 1
    if a >= b:
        return None
    if "\n" in text[a:b]:
        out, changed, starts = text, False, [a] + [i + 1 for i in range(a, b) if text[i] == "\n"]
        for s in reversed(starts):
            e = text.find("\n", s, b)
            got = add_mark(out, s, b if e < 0 else e)
            if got is not None:
                out, changed = got, True
        return out if changed else None
    spans = mark_spans(text)
    if any(ia <= a and b <= ib for _, _, ia, ib in spans):
        return None
    got = grow_selection(text, a, b, spans)
    if got is None:
        return None
    a, b = got
    inner = text[a:b].replace("==", "")
    if not inner or inner[0] == "=" or inner[-1] == "=" or "\n" in inner:
        return None
    if (a > 0 and text[a - 1] == "=") or (b < len(text) and text[b] == "="):
        return None
    out = f"{text[:a]}=={inner}=={text[b:]}"
    return None if out == text else out


REFLECTION_HEAD_RE = re.compile(r"^## 读后感[ \t]*$", re.M)
READ_ORIGINAL = "\n[阅读原文]("
_NEXT_SECTION_RE = re.compile(r"^## ", re.M)

# 程序生成的列表页，不是拿来读的文章
_LIST_PAGES = {"索引.md", "摘录.md"}


def annotatable(rel: str) -> bool:
    """rel 是相对笔记库根目录的路径（「Spark/剪藏/x.md」「output/复盘/y.md」）。
    Spark/ 和 output/ 下的 Markdown 都能做笔记；剪藏索引、摘录、节目 / 会议文件夹的总览页
    （「Spark/All-In Podcast/All-In Podcast.md」）这类生成的列表页除外。"""
    rel = str(rel or "").replace("\\", "/").strip("/")
    parts = rel.split("/")
    if not rel.endswith(".md") or len(parts) < 2 or parts[0] not in (vault.SPARK_DIRNAME, vault.REPORTS_DIRNAME):
        return False
    if any(not p or p.startswith(".") for p in parts):
        return False
    name = parts[-1]
    if name in _LIST_PAGES:
        return False
    return not (len(parts) >= 3 and name == parts[-2] + ".md")


def note_defs(text: str) -> dict[int, str]:
    return {int(m.group(1)): m.group(2).strip() for m in NOTE_DEF_RE.finditer(text)}


def reflection_range(text: str) -> tuple[int, int] | None:
    """「## 读后感」一节的范围：到下一个「## 」或第一条批注脚注为止。文章自己也可能有叫「读后感」的小标题：
    剪藏只认「阅读原文」后面的，都取最后一个（同手机 DocEdit.reflectionRange）。"""
    frm = text.rfind(READ_ORIGINAL)
    frm = frm + len(READ_ORIGINAL) if frm >= 0 else 0
    heads = list(REFLECTION_HEAD_RE.finditer(text, frm))
    if not heads:
        return None
    start = heads[-1]
    ends = [m.start() for m in (_NEXT_SECTION_RE.search(text, start.end()), NOTE_DEF_RE.search(text, start.end())) if m]
    return start.start(), min(ends) if ends else len(text)


def reflection(text: str) -> str:
    r = reflection_range(text)
    if not r:
        return ""
    lines = text[r[0]:r[1]].split("\n")[1:]
    return "\n".join(ln[1:] if ln.startswith(("\\#", "\\[^")) else ln for ln in lines).strip()


def without_reflection(text: str) -> str:
    """正文里不重复画读后感：阅读页在文末单画一张能改的卡。"""
    r = reflection_range(text)
    return text[:r[0]] + text[r[1]:] if r else text


def with_reflection(text: str, body: str) -> str:
    """写上（或改掉、清空）读后感。放在批注脚注前面，没有脚注就放在最后。"""
    out = text
    r = reflection_range(out)
    if r:
        head, tail = out[:r[0]].rstrip("\n"), out[r[1]:].lstrip("\n")
        out = head + "\n\n" + tail if tail else head + "\n"
    # 自己写的一行要是以 # 或 [^ 开头，会被当成下一节或批注脚注，前面加个反斜杠（Markdown 里照样显示原字）
    b = "\n".join("\\" + ln if ln.startswith(("#", "[^")) else ln for ln in body.strip().split("\n"))
    if not b:
        return out.strip("\n") + "\n"
    section = f"## 读后感\n\n{b}\n\n"
    d = NOTE_DEF_RE.search(out)
    if d:
        return out[:d.start()] + section + out[d.start():]
    return out.strip("\n") + "\n\n" + section.strip("\n") + "\n"


def has_notes(text: str) -> bool:
    return bool(MARK_RE.search(text) or NOTE_DEF_RE.search(text) or reflection_range(text))


# ---- 星标：文件头里的 starred: true（同手机 DocEdit.starring）。剪藏、小结、整理稿、会议资料、报告……
# 能做笔记的文件都能加。一期节目的星标加在它的小结上，没有小结的（简讯）加在整理稿上。
_FRONT_RE = re.compile(r"\A---\n(.*?)\n?---[ \t]*(?:\n|\Z)", re.S)
_STAR_LINE_RE = re.compile(r"^starred:[ \t]*true[ \t]*$", re.M)


def is_starred(text: str) -> bool:
    m = _FRONT_RE.match(text or "")
    return bool(m and _STAR_LINE_RE.search(m.group(1)))


def with_star(text: str, on: bool) -> str:
    """加上或去掉星标。没有文件头的（整理稿、文字记录、报告）加星标时补一段文件头；
    取消时文件头里只剩空的就整段去掉，文件回到原样。"""
    m = _FRONT_RE.match(text)
    if not m:
        return f"---\nstarred: true\n---\n\n{text.lstrip(chr(10))}" if on else text
    head = [ln for ln in m.group(1).split("\n") if ln.strip() and not ln.startswith("starred:")]
    if on:
        head.append("starred: true")
    rest = text[m.end():]
    if not head:
        return rest.lstrip("\n")
    return "---\n" + "\n".join(head) + "\n---\n" + rest


# ---- 稍后再读：文件头里的 later: <加入的时刻>（同星标，所有能加星标的文件都能加）。
# 写法：「later: 2026-11-24T10:00:00+00:00」（本机时区、到秒、带时差，doctime.iso）。认的时候只看这一行在不在、
# 值是不是空或 false，不看时钟：「later: true」（不带时刻的写法）也算，只是排在带时刻的后面。
# 位置、没有文件头时补一段、文件头只剩空时整段去掉，都同 with_star。已经在稍后再读里的再加一次，文件不变（时刻不刷新）。
_LATER_LINE_RE = re.compile(r"^later:[ \t]*(.*?)[ \t]*$", re.M)


def later_value(text: str) -> str:
    """文件头里 later: 后面的值（去掉两头的引号）；不在稍后再读里返回空串。"""
    m = _FRONT_RE.match(text or "")
    if not m:
        return ""
    for v in _LATER_LINE_RE.findall(m.group(1)):
        v = v.strip().strip('"').strip("'").strip()
        if v and v.lower() != "false":
            return v
    return ""


def is_later(text: str) -> bool:
    return bool(later_value(text))


def later_at(text: str):
    """加入稍后再读的时刻（带时区的 datetime）；值是 true 或认不出的返回 None。"""
    from core import doctime
    from datetime import datetime
    w = doctime.parse(later_value(text))
    return w if isinstance(w, datetime) else None


def with_later(text: str, on: bool, value: str = "") -> str:
    """加进或移出稍后再读。value：要写的时刻（ISO 带时差），空着用现在。"""
    if on and is_later(text):
        return text
    m = _FRONT_RE.match(text)
    if on and not value:
        from core import doctime
        value = doctime.iso(doctime.now())
    if not m:
        return f"---\nlater: {value}\n---\n\n{text.lstrip(chr(10))}" if on else text
    head = [ln for ln in m.group(1).split("\n") if ln.strip() and not ln.startswith("later:")]
    if on:
        head.append(f"later: {value}")
    rest = text[m.end():]
    if not head:
        return rest.lstrip("\n")
    return "---\n" + "\n".join(head) + "\n---\n" + rest


# ---- 占位剪藏：存链接时正文没抓到，文件头记 stub: true，「## 正文」里一句说明。补抓成功后去掉这一行。
_STUB_LINE_RE = re.compile(r"^stub:[ \t]*true[ \t]*$", re.M)


def is_stub(text: str) -> bool:
    m = _FRONT_RE.match(text or "")
    return bool(m and _STUB_LINE_RE.search(m.group(1)))


def _body(text: str) -> str:
    """找划线的范围：文件头不算；剪藏从「## 摘要」（有的话）或「## 正文」后面看起；读后感、脚注定义去掉。"""
    return NOTE_DEF_RE.sub("", without_reflection(text[_body_start(text):]))


_BODY_HEAD = "\n## 正文\n"
_BODY_HEAD_RE = re.compile(re.escape(_BODY_HEAD))
_SUMMARY_HEAD_RE = re.compile(r"\n## 摘要\n")


def _scope(text: str) -> tuple[int, int]:
    """(划线范围的起点, 正文的起点)。文件头后面；剪藏的正文是「## 正文」后面。
    「## 正文」前面有「## 摘要」的（剪藏、论文、剪藏格式的信息文章），摘要里的划线也算：起点是「## 摘要」后面。
    只认正文前面的那个「## 摘要」：文章自己正文里叫「摘要」的小标题不算。同手机 ReadingNote.scope。"""
    start = 0
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end >= 0:
            start = end + 4
    m = _BODY_HEAD_RE.search(text, start)
    if not m:
        return start, start
    s = _SUMMARY_HEAD_RE.search(text, start, m.start() + 1)
    return (s.end() if s else m.end()), m.end()


def _body_start(text: str) -> int:
    """划线范围从哪儿开始（同 _body）：文件头后面；剪藏是「## 摘要」或「## 正文」后面。"""
    return _scope(text)[0]


def _inside_mark(text: str, i: int) -> bool:
    """text[i] 是不是落在某处 ==划线== 里面（按 MARK_PATTERN 认，只看这一行）。"""
    lo = text.rfind("\n", 0, i) + 1
    hi = text.find("\n", i)
    line = text[lo:len(text) if hi < 0 else hi]
    return any(s <= i - lo < e for s, e, _, _ in mark_spans(line))


CARRIED_HEADING = "## 以前的划线"


def _carried_block(missed: list[str]) -> str:
    """接在文末的「以前的划线」一节（同手机 StubClip.carryNotes、DocEdit.withCarried）。missed 是「- ==字==[^note-N]」这样的行。"""
    return f"\n\n{CARRIED_HEADING}\n\n重新生成后原文里找不到这几处了，批注还在。\n\n" + "\n".join(missed) + "\n"


def _defs_start(text: str) -> int | None:
    """文末批注脚注那一块从哪儿开始：只认文件末尾连着的脚注行（中间可以有空行），
    正文里碰巧以「[^note-N]:」开头的行不算。没有返回 None（同手机 DocEdit.defsStart）。"""
    start, pos = None, len(text)
    for ln in reversed(text.split("\n")):
        pos -= len(ln)
        if NOTE_DEF_RE.match(ln):
            start = pos
        elif ln.strip():
            break
        pos -= 1
    return start


def with_carried(text: str, missed: list[str]) -> str:
    """把找不到原处的划线放进「以前的划线」：在读后感、文末批注脚注前面；都没有就放在最后。批注号原样跟着，脚注不动。"""
    if not missed:
        return text
    ends = [d for d in (_defs_start(text),) if d is not None]
    r = reflection_range(text)
    if r:
        ends.append(r[0])
    if not ends:
        return text.rstrip("\n") + _carried_block(missed)
    at = min(ends)
    return text[:at].rstrip("\n") + _carried_block(missed) + "\n" + text[at:]


# 不能往里划的：链接、图片的地址「](…)」，行内代码「`…`」，批注号「[^note-3]」
_NO_MARK_RE = re.compile(r"\]\([^)\n]*\)|`[^`\n]*`|\[\^[^\]\n]*\]")
_REFS_RE = re.compile(r"(?:\[\^note-\d+\])*")
_REF_RE = re.compile(r"\[\^note-\d+\]")


def _can_mark(text: str, i: int, n: int) -> bool:
    """text[i:i+n] 能不能划上：不在已有划线里；两头不挨着「=」（挨着会写出「====」，两处都认不出来）；
    不在链接地址、行内代码、批注号里（同手机 DocEdit.canMark）。"""
    if _inside_mark(text, i) or text[i - 1:i] == "=" or text[i + n:i + n + 1] == "=":
        return False
    lo = text.rfind("\n", 0, i) + 1
    hi = text.find("\n", i)
    line = text[lo:len(text) if hi < 0 else hi]
    a, b = i - lo, i - lo + n
    return not any(m.start() < b and a < m.end() for m in _NO_MARK_RE.finditer(line))


def _place(out: str, want: str, refs: str, regions: list[tuple[int, int]]) -> str | None:
    """按先后在 regions（[(起, 止)]）里找 want：已经划着的（调用方先标过了，或同样的字前面一处刚划上）只补上它还没有的批注号；
    没划的找第一处能划的（_can_mark）原处划上。都找不到返回 None，调用方放进「以前的划线」。批注号不会丢、不会重复。"""
    pat = f"=={want}=="
    for a, b in regions:
        j = out.find(pat, a, b)
        while j >= 0 and (out[j - 1:j] == "=" or out[j + len(pat):j + len(pat) + 1] == "="):
            j = out.find(pat, j + 1, b)
        if j >= 0:
            k = _REFS_RE.match(out, j + len(pat)).end()
            have = set(_REF_RE.findall(out, j + len(pat), k))
            add = "".join(r for r in _REF_RE.findall(refs) if r not in have)
            return out[:k] + add + out[k:]
        i = out.find(want, a, b)
        while i >= 0 and not _can_mark(out, i, len(want)):
            i = out.find(want, i + 1, b)
        if i >= 0:
            return f"{out[:i]}=={want}=={refs}{out[i + len(want):]}"
    return None


def carry_summary_marks(old: str, new: str) -> tuple[str, list[str]]:
    """重写摘要时旧「## 摘要」一节里的划线接到新的一节上（同手机 DocEdit.carrySummaryMarks）：
    新摘要里找得到同样的字就原处划上，批注号跟着；找不到的返回成「- ==字==[^note-N]」行，交给 with_carried。
    返回 (新的一节, 找不到的行)。每个批注号只落在一处，不会重复。"""
    out, missed = new, []
    head = "## 摘要\n"
    start = len(head) if new.startswith(head) else 0
    for mk in MARK_RE.finditer(old):
        text, refs = mk.group(1), mk.group(2)
        placed = _place(out, text, refs, [(start, len(out))])
        if placed is None:
            missed.append(f"- =={text}=={refs}")
        else:
            out = placed
    return out, missed


def carry_over(old: str, new: str, locate=None, renamed: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """整篇重新生成时把旧文件里的笔记接到新内容上（见 _carry_notes），星标、稍后再读（连同加入的时刻）也留着。"""
    out, moved = _carry_notes(old, new, locate, renamed)
    if old and is_starred(old) and not is_starred(out):
        out = with_star(out, True)
    if old and is_later(old) and not is_later(out):
        out = with_later(out, True, later_value(old))
    return out, moved


def _carry_notes(old: str, new: str, locate=None, renamed: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """整篇重新生成（小结、专题、整理稿重跑）时，把旧文件里的笔记接到新内容上：
    - 划线：同样的字还在就原处划上，批注跟着挂上；locate(text, 字) 给了的话，措辞变了的划到最像的那句
      （返回 (起, 止) 或 None）；还找不到的放进文末「以前的划线」，照样是划线，批注不丢；
    - 读后感整节接回去；批注脚注都留着。
    renamed：调用方已经换成新措辞的划线 {旧字: 新字}。返回 (新内容, {旧字: 新字}（措辞变了的）)。"""
    if not old or not has_notes(old):
        return new, {}
    renamed = renamed or {}
    defs = note_defs(old)
    out, moved, missed = new, {}, []
    scope = _body(old)
    # 旧文件摘要里的划线（正文标题前面的）：先在新摘要里找，找不到再到正文里找；正文里的划线照旧只在正文里找
    s_old, b_old = _scope(old)
    cut = _BODY_HEAD_RE.search(scope) if s_old < b_old else None
    for mk in MARK_RE.finditer(scope):
        text, refs = mk.group(1), mk.group(2)
        want = renamed.get(text, text)
        s_start, start = _scope(out)
        regions = [(start, len(out))]
        if cut and mk.start() < cut.start() and s_start < start:
            regions.insert(0, (s_start, start - len(_BODY_HEAD)))
            start = s_start
        placed = _place(out, want, refs, regions)
        if placed is not None:
            out = placed
            continue
        span = locate(out, text) if locate else None
        if span and span[0] >= start and "==" not in out[span[0]:span[1]] and not _inside_mark(out, span[0]):
            a, b = span
            moved[text] = out[a:b]
            out = f"{out[:a]}=={out[a:b]}=={refs}{out[b:]}"
            continue
        missed.append(f"- =={text}=={refs}")
    if missed:
        out = out.rstrip("\n") + _carried_block(missed)
    old_reflection = reflection(old)
    if old_reflection and not reflection(out):
        out = with_reflection(out, old_reflection)
    have = note_defs(out)
    extra = [f"[^note-{i}]: {t}" for i, t in sorted(defs.items()) if i not in have]
    if extra:
        out = out.rstrip("\n") + "\n\n" + "\n".join(extra) + "\n"
    return out, moved


def reading_note(text: str) -> dict:
    """一篇的笔记：{reflection, items: [{section, mark, notes}], loose: [没挂在划线上的批注]}。"""
    defs = note_defs(text)
    section, items, used = "", [], set()
    # 摘要里的划线都归在「摘要」名下（摘要自己的小标题不算）；到了「## 正文」照旧从空的小节名开始
    s_start, b_start = _scope(text)
    in_summary = s_start < b_start
    if in_summary:
        section = "摘要"
    for line in _body(text).split("\n"):
        if in_summary and line == "## 正文":
            in_summary, section = False, ""
            continue
        h = re.match(r"#{2,4} +(.+)$", line)
        if h and in_summary:
            continue
        if h:
            section = h.group(1).strip()
            continue
        if "==" not in line:
            continue
        for mk in MARK_RE.finditer(line):
            ids = [int(x) for x in re.findall(r"\[\^note-(\d+)\]", mk.group(2)) if int(x) in defs]
            used.update(ids)
            items.append({"section": section, "mark": mk.group(1), "notes": [defs[i] for i in ids]})
    loose = [defs[i] for i in sorted(defs) if i not in used and defs[i]]
    return {"reflection": reflection(text), "items": items, "loose": loose}


def is_empty(note: dict) -> bool:
    return not (note["items"] or note["loose"] or note["reflection"])


def plain_inline(s: str) -> str:
    return re.sub(r"\*\*|__|`|\[\^note-\d+\]", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s))


def prompt_lines(text: str, max_marks: int = 12) -> str:
    """写复盘、起草时附在这篇后面的几行：读后感、划线、批注（同手机 ReadingNote.promptLines）。没有就是空串。"""
    n = reading_note(text)
    out = []
    if n["reflection"]:
        out.append(f"我的读后感：{n['reflection']}")
    if n["items"]:
        out.append("我的划线和批注：")
    for it in n["items"][:max_marks]:
        mark = plain_inline(it["mark"]).strip()
        out.append("- " + (mark[:220] + "…" if len(mark) > 220 else mark))
        out += [f"  批注：{t}" for t in it["notes"]]
    # 划线多、没列出来的那几处，挂着的批注照样给
    out += [f"批注：{t}" for it in n["items"][max_marks:] for t in it["notes"]]
    out += [f"批注：{t}" for t in n["loose"]]
    return "\n".join(out)


def note_markdown(title: str, source: str, url: str, n: dict) -> str:
    """整篇笔记的 Markdown：贴到别处用（同手机 ReadingNote.markdown）。"""
    out = [f"# {title}", ""]
    src = "，".join(x for x in (source, f"[原文]({url})" if url else "") if x)
    if src:
        out += [src, ""]
    if n["reflection"]:
        out += ["## 读后感", "", n["reflection"], ""]
    if n["items"]:
        out += ["## 划线和批注", ""]
        last = None
        for it in n["items"]:
            if it["section"] != last and it["section"]:
                out += [f"### {it['section']}", ""]
            last = it["section"]
            out += [f"> {plain_inline(it['mark'])}", ""]
            out += sum(([f"批注：{t}", ""] for t in it["notes"]), [])
    if n["loose"]:
        out += ["## 其他批注", ""] + [f"- {t}" for t in n["loose"]] + [""]
    return "\n".join(out).strip("\n") + "\n"


# ---- 全库有笔记的文件：按修改时间和大小记着，没变的不再读

_CACHE: dict[str, tuple[int, int, dict | None]] = {}
_CACHE_LOCK = threading.Lock()
_MARKERS = (b"==", b"[^note-", "## 读后感".encode())


def _note_of(full: str, st: os.stat_result) -> dict | None:
    with open(full, "rb") as f:
        data = f.read()
    if not any(m in data for m in _MARKERS):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    n = reading_note(text)
    return None if is_empty(n) else n


def annotated_docs(root: str = "") -> list[tuple[str, float, dict]]:
    """笔记库里有划线、批注或读后感的文件：[(相对库根的路径, 修改时间, 笔记)]，最近改过的在前。"""
    root = os.path.realpath(root or vault.vault_root())
    out, seen = [], set()
    for top in (vault.SPARK_DIRNAME, vault.REPORTS_DIRNAME):
        base = os.path.join(root, top)
        for d, dirs, files in os.walk(base):
            # 保险箱（Spark/保险箱/）里的不读（docs/方案-保险箱.md §6）
            dirs[:] = [x for x in dirs if not x.startswith(".")
                       and not (d == base and top == vault.SPARK_DIRNAME and layout.is_vault_rel(x))]
            for name in files:
                if not name.endswith(".md"):
                    continue
                full = os.path.join(d, name)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                if not annotatable(rel):
                    continue
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                seen.add(rel)
                with _CACHE_LOCK:
                    hit = _CACHE.get(rel)
                if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                    n = hit[2]
                else:
                    try:
                        n = _note_of(full, st)
                    except OSError:
                        continue
                    with _CACHE_LOCK:
                        _CACHE[rel] = (st.st_mtime_ns, st.st_size, n)
                if n:
                    out.append((rel, st.st_mtime, n))
    with _CACHE_LOCK:
        for gone in set(_CACHE) - seen:
            _CACHE.pop(gone, None)
    return sorted(out, key=lambda r: r[1], reverse=True)


# ---- 推荐到云端广场前去掉笔记（Spark Cloud v0.3，temp/cloud-分类订阅和广场-spec.md 4.2 节）
# 剪藏推荐上云前，客户端先调 strip_notes：划线还原成原文，批注号、批注脚注、读后感、「以前的划线」一节、
# 正文开头的「- 备注：」一行都去掉；文件头只留 SHARE_FRONT_KEYS。服务端用 notes_left 再查一遍。
# 两边都跳过代码块和行内代码（同一行里成对的单个反引号）。代码块照 CommonMark 的围栏（反引号 ``` 和波浪号 ~~~）：
#   开头行：行首最多 3 个空格，3 个以上反引号或波浪号；反引号围栏的信息串里不能有反引号，~~~ 的信息串什么都行；
#   关闭行：行首最多 3 个空格，跟开头行同一种字符，个数不少于开头行，后面只能有空格；
#   没关上的开头行不算代码，当正文（免得一个落单的 ``` 或 ~~~ 把后面的笔记全藏起来）。
#   缩进 4 格的代码块不支持（不算代码，按正文去笔记）：跟列表续行分不清，客户端也不认。
# 服务端 notes_left 另在不跳过代码的正文上查行首的「## 读后感」「[^note-」，代码里有这两样也拒（只多一次 400）。
# 手机、Mac 的 Swift 版读同一组用例 tests/fixtures/strip_notes_cases.json 对表。个人版别的函数不受影响。
SHARE_FRONT_KEYS = ("title", "source", "url", "author", "date", "published", "lang")
CODE_MASK = ""
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?:(`{3,})[^`]*|(~{3,}).*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_SHARE_DROP_HEAD_RE = re.compile(r"^## (?:读后感|以前的划线)[ \t]*$", re.M)
_SHARE_REFLECTION_RE = re.compile(r"^## 读后感[ \t]*$", re.M)
_SHARE_SECTION_END_RE = re.compile(r"^#{1,2} ", re.M)
_SHARE_DEF_RE = re.compile(r"^\[\^note-[^\]\n]*\]:.*(?:\n|\Z)(?:[ \t]*\n)*", re.M)
_SHARE_REF_RE = re.compile(r"\[\^note-[^\]\n]*\]")
_SHARE_REMARK_RE = re.compile(r"^- 备注：.*(?:\n|\Z)", re.M)
_FIRST_H2_RE = re.compile(r"^## ", re.M)
_RAW_NOTE_LINE_RE = re.compile(r"^(?:## 读后感[ \t]*$|\[\^note-)", re.M)


def mask_code(text: str) -> str:
    """代码块、行内代码里的字换成 CODE_MASK（换行不换），长度不变。去笔记、服务端检查都在它上面找。"""
    lines = text.split("\n")
    code = _fenced_lines(lines)
    return "\n".join(CODE_MASK * len(ln) if i in code else _INLINE_CODE_RE.sub(lambda m: CODE_MASK * len(m.group(0)), ln)
                     for i, ln in enumerate(lines))


def _fenced_lines(lines: list[str]) -> set[int]:
    """代码块占的行号（含开头行、关闭行）。规则见上面的说明。"""
    n = len(lines)
    closes = {"`": [0] * n, "~": [0] * n}     # closes[字符][i]：第 i 行是这种字符的关闭行时的个数，不是为 0
    for i, ln in enumerate(lines):
        if m := _FENCE_CLOSE_RE.match(ln):
            closes[m.group(1)[0]][i] = len(m.group(1))
    later = {}                                # later[字符][i]：第 i 行及以后这种字符最长的关闭行
    for ch, cl in closes.items():
        lt = [0] * (n + 1)
        for i in range(n - 1, -1, -1):
            lt[i] = max(cl[i], lt[i + 1])
        later[ch] = lt
    code: set[int] = set()
    i = 0
    while i < n:
        m = _FENCE_OPEN_RE.match(lines[i])
        fence = m and (m.group(1) or m.group(2))
        if fence and later[fence[0]][i + 1] >= len(fence):
            k, cl = len(fence), closes[fence[0]]
            j = next(j for j in range(i + 1, n) if cl[j] >= k)
            code.update(range(i, j + 1))
            i = j + 1
            continue
        i += 1
    return code


def split_front(text: str) -> tuple[str, str]:
    """(文件头那一段，含两条 ---；没有是空串, 后面的正文)。"""
    m = _FRONT_RE.match(text or "")
    return (text[:m.end()], text[m.end():]) if m else ("", text or "")


def share_front(text: str) -> str:
    """文件头只留 SHARE_FRONT_KEYS（键后面缩进的续行跟着键走）；一个都不剩就整段去掉。正文不动。"""
    m = _FRONT_RE.match(text or "")
    if not m:
        return text
    keep, on = [], False
    for ln in m.group(1).split("\n"):
        if ln[:1] in (" ", "\t") or (ln.startswith("- ") and ":" not in ln):
            if on:
                keep.append(ln)
            continue
        on = ":" in ln and ln.split(":", 1)[0].strip() in SHARE_FRONT_KEYS
        if on:
            keep.append(ln)
    rest = text[m.end():]
    if not keep:
        return rest.lstrip("\n")
    return "---\n" + "\n".join(keep) + "\n---\n" + rest


def _strip_body(body: str) -> str:
    masked = mask_code(body)
    drop = bytearray(len(body))

    def cut(a: int, b: int) -> None:
        drop[a:b] = b"\x01" * (b - a)

    for h in _SHARE_DROP_HEAD_RE.finditer(masked):
        nxt = _SHARE_SECTION_END_RE.search(masked, h.end())
        cut(h.start(), nxt.start() if nxt else len(body))
    for m in _SHARE_DEF_RE.finditer(masked):
        cut(m.start(), m.end())
    first = _FIRST_H2_RE.search(masked)
    for m in _SHARE_REMARK_RE.finditer(masked, 0, first.start() if first else len(masked)):
        cut(m.start(), m.end())
    for m in MARK_RE.finditer(masked):
        if drop[m.start()]:
            continue
        cut(m.start(), m.start(1))
        cut(m.end(1), m.end())
    for m in _SHARE_REF_RE.finditer(masked):
        cut(m.start(), m.end())
    out = "".join(c for c, d in zip(body, drop) if not d)
    return out.rstrip("\n") + "\n" if out.strip() else ""


def strip_notes(text: str) -> str:
    """推荐剪藏前去掉自己的笔记（见上面的说明）。纯函数：不读文件、不看设置。"""
    front, body = split_front(share_front(text or ""))
    return front + _strip_body(body)


def notes_left(text: str) -> list[str]:
    """服务端检查：正文（文件头后面）还剩的笔记，没有是空列表。mark、note、reflection 在代码以外查；
    raw_line：不跳过代码时行首还有「## 读后感」或「[^note-」；remark：第一个「## 」前还有「- 备注：」一行。"""
    body = split_front(text or "")[1]
    masked = mask_code(body)
    out = []
    if MARK_TEXT_RE.search(masked):
        out.append("mark")
    if "[^note-" in masked:
        out.append("note")
    if _SHARE_REFLECTION_RE.search(masked):
        out.append("reflection")
    if _RAW_NOTE_LINE_RE.search(body):
        out.append("raw_line")               # 不跳过代码也查：行首的读后感标题或批注脚注（在代码块里也拒，从严）
    first = _FIRST_H2_RE.search(masked)
    if _SHARE_REMARK_RE.search(masked, 0, first.start() if first else len(masked)):
        out.append("remark")
    return out
