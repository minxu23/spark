"""旧写法的信息文章（Spark/信息跟进/<订阅>/x.md）换成剪藏写法。只是纯函数，不碰文件。

旧写法（apps/summit2md/tracking.render_note）：
    # 标题
    - 来源：…  - 发布时间：…  - 收录时间：…  - 原文链接：…  （- 正文取自：…）
    ## 小结
    **一句话**
    要点……
    ## 原文
    抓来的正文……
    （## 以前的划线、## 读后感、[^note-N]: 批注）

新写法（同剪藏 core/clip_compose.render）：文件头写 title、source、url、published、published_at、clipped、
clipped_at、tldr（不写 tags，标签照旧在 .tags.json）；原有的 starred:、later: 这类行放在文件头最后。
「## 小结」改叫「## 摘要」，第一行整行粗体的一句话去掉外面两对星号；「## 原文」改叫「## 正文」，
正文后面加一行「[阅读原文](网址)」；「- 原文链接：」一行删掉（网址进文件头和文末那行）。别的一字不动。

保护规则：带划线（==）或批注号（[^note-）的行不删、不改（一句话那行去外层星号除外）。
「- 原文链接：」一行带笔记的留着，列进报告。

convert 不按时钟做任何取舍；时间行照文件里写着的那天和时差写进文件头（不换算到这台电脑的时区）。
check 是写入前逐篇核对，不过就别写（tools/migrate_feed_articles.py）。
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from core import annotations, clip_compose, doctime, track_translate

SUMMARY_HEAD = "\n## 小结\n"
ORIGINAL_HEAD = "\n## 原文\n"
NEW_SUMMARY_HEAD = "\n## 摘要\n"
NEW_BODY_HEAD = "\n## 正文\n"
LINK_PREFIX = "- 原文链接："
CARRIED = "\n" + annotations.CARRIED_HEADING
# 新文件头里由这里写的键：原有文件头里已经有这些键的，形状跟想的不一样，不改
OWN_KEYS = ("title", "source", "url", "published", "published_at", "clipped", "clipped_at", "tags", "tldr")

# 报告里的类别（convert 返回的 notes 是 (类别, 说明) 的列表）
NEW_ALREADY = "已是新格式"
SHAPE = "形状不符"
NO_LINK = "没有原文链接"
LINK_WITH_NOTES = "原文链接一行带笔记"
TIME_UNREAD = "时间行认不出"
NO_TLDR = "没有一句话"
ODD_HEADINGS = "原文里有「## 」行"
AMBIGUOUS = "读后感认不准"     # 原文里也有「## 读后感」「## 以前的划线」这类小节标题，分不清哪段是自己写的：不改

_REF_RE = re.compile(r"\[\^note-\d+\]")


def _has_notes(line: str) -> bool:
    return "==" in line or "[^note-" in line


def plain(s: str) -> str:
    """去掉划线记号和批注号后的纯文字（写进文件头的 title、tldr、url 用）。"""
    return _REF_RE.sub("", annotations.MARK_TEXT_RE.sub(r"\1", s)).strip()


@dataclass
class Old:
    """旧写法一篇拆开的几块（都是原文里的子串，拼回去就是原文）。"""
    front: list[str]        # 文件头的行（含首尾 ---），没有就是空
    head: str               # 正文开头到「## 小结」前面（标题和说明行），不含最后的换行
    summary: str            # 「## 小结」标题行后面到「## 原文」标题行前面
    original: str           # 「## 原文」一节的正文（前后的空行不算；第一行行首的空白、缩进照留）
    tail: str               # 正文后面的：以前的划线、读后感、批注定义（前面的空白去掉）
    title: str
    header_items: list[str]


def _front_ok(front: list[str]) -> str:
    for ln in front[1:-1]:
        key = ln.split(":", 1)[0].rstrip()   # 多行值的续行（前面有空格）不算键
        if key in OWN_KEYS:
            return f"文件头里已经有 {key}:"
    return ""


def is_old_format(text: str) -> bool:
    """「## 小结」「## 原文」是这篇的结构：先有「## 小结」，后面有「## 原文」，「## 原文」前面没有「## 正文」。
    原文里引用的一行「## 正文」骗不了它（track_translate.is_clip_format 只看有没有「## 正文」）。"""
    s = text.find(SUMMARY_HEAD)
    if s < 0:
        return False
    o = text.find(ORIGINAL_HEAD, s + len(SUMMARY_HEAD) - 1)
    if o < 0:
        return False
    return NEW_BODY_HEAD not in text[:o + 1]


def is_new_format(text: str) -> bool:
    """剪藏写法：有文件头，有「## 正文」，而且不是旧写法。"""
    front, _body = doctime.split_front(text)
    return bool(front) and NEW_BODY_HEAD in text and not is_old_format(text)


def body_end(text: str, start: int) -> int:
    """旧写法「## 原文」正文到哪儿为止（§4.2 第 4 步）：「## 以前的划线」、读后感一节的开头、
    第一条批注定义、文末，取最先出现的。start：正文开始处。"""
    ends = [len(text)]
    c = text.find(CARRIED, start - 1)
    if c >= 0:
        ends.append(c)
    r = annotations.reflection_range(text)
    if r and r[0] >= start:
        ends.append(r[0])
    d = annotations.NOTE_DEF_RE.search(text, start)
    if d:
        ends.append(d.start())
    return min(ends)


def parse_old(text: str) -> tuple[Optional[Old], str]:
    """拆开旧写法的一篇。不是旧写法、形状不对返回 (None, 原因)。"""
    if text.startswith("\ufeff"):
        return None, "文件开头有 BOM"
    if "\r" in text:
        return None, "CRLF 换行"
    if not is_old_format(text):
        return None, "没有「## 小结」「## 原文」两节"
    front, body_lines = doctime.split_front(text)
    if text.startswith("---\n") and not front:
        return None, "文件头没有结尾的 ---"
    why = _front_ok(front)
    if why:
        return None, why
    span = doctime.header_span(body_lines)
    if span is None:
        return None, "正文开头不是「# 标题」"
    t, start, end = span
    off = len("\n".join(front)) + 1 if front else 0      # 正文在整篇里从哪儿开始
    body = text[off:]
    head_len = len("\n".join(body_lines[:end]))
    s = body.find(SUMMARY_HEAD)
    if s < head_len:
        return None, "「## 小结」在说明行前面"
    o = body.find(ORIGINAL_HEAD, s + len(SUMMARY_HEAD) - 1)
    a = off + o + len(ORIGINAL_HEAD)
    b = body_end(text, a)
    why = _ambiguous(text, a, b)
    if why:
        return None, why
    # 只去掉前后整行空白的行：正文第一行行首的缩进（代码块、全角空格）一字不动
    seg = text[a:b].split("\n")
    ia = a
    while seg and not seg[0].strip():
        ia += len(seg.pop(0)) + 1
    while seg and not seg[-1].strip():
        seg.pop()
    original = "\n".join(seg)
    return Old(front=front, head=body[:s], summary=body[s + len(SUMMARY_HEAD):o],
               original=original, tail=text[ia + len(original):].lstrip(),
               title=body_lines[t][2:].strip(), header_items=body_lines[start:end]), ""


def _ambiguous(text: str, a: int, b: int) -> str:
    """正文后面（以前的划线、读后感、批注定义）认得准吗？认不准返回原因（以 AMBIGUOUS 开头），认得准返回空串。
    读后感按手机和阅读页同一个函数找（annotations.reflection_range，取最后一个「## 读后感」）；
    原文里也有一行「## 读后感」时，前面那行留在正文里还是算读后感说不准，不改。"""
    if any(annotations.REFLECTION_HEAD_RE.match(ln) for ln in text[a:b].split("\n")):
        return f"{AMBIGUOUS}：原文里也有「## 读后感」一行"
    seen = set()
    for ln in text[b:].split("\n"):
        if not ln.startswith("## "):
            continue
        key = "读后感" if annotations.REFLECTION_HEAD_RE.match(ln) else \
            "以前的划线" if ln.rstrip() == annotations.CARRIED_HEADING else ""
        if not key:
            return f"{AMBIGUOUS}：正文后面有认不出的小节「{ln.strip()}」"
        if key in seen:
            return f"{AMBIGUOUS}：「## {key}」出现了不止一次"
        seen.add(key)
    return ""


def _tldr_line(summary: str) -> tuple[str, str, str]:
    """(新的摘要正文, 一句话的纯文字, 第一行原样)。第一条非空行整行是「**…**」：去掉外面两对星号；
    整行是「==**…**==」（连星号一起划的）：那行不动，一句话照样取。别的情况一句话是空的。"""
    lines = summary.split("\n")
    i = next((k for k, ln in enumerate(lines) if ln.strip()), None)
    if i is None:
        return summary, "", ""
    ln = lines[i]
    s = ln.strip()
    if len(s) > 4 and s.startswith("**") and s.endswith("**") and "**" not in s[2:-2]:
        inner = s[2:-2]
        lead = ln[:len(ln) - len(ln.lstrip())]
        lines[i] = lead + inner
        return "\n".join(lines), plain(inner), ln
    m = annotations.MARK_RE.fullmatch(s)
    if m and m.group(1).startswith("**") and m.group(1).endswith("**") and "**" not in m.group(1)[2:-2]:
        return summary, plain(m.group(1)[2:-2]), ln
    return summary, "", ln


def _value(line: str) -> str:
    return line.split("：", 1)[1].strip() if "：" in line else ""


def _when(head_items: list[str], kind: str) -> tuple[Optional[doctime.When], bool]:
    """文档头里这一类时间行（pub / cap）的值；(值, 有这行但认不出)。"""
    for ln in head_items:
        k = doctime.time_line_kind(ln)
        if k.startswith(kind):
            v = doctime.parse(_value(ln))
            return v, v is None
    return None, False


def _row_entry(row) -> dict:
    if not isinstance(row, dict):
        return {}
    e = row.get("entry")
    return e if isinstance(e, dict) else row


def _iso_own(v: datetime) -> str:
    """时刻照它自己的时差写成 ISO（不换算到这台电脑的时区）。"""
    return v.replace(microsecond=0).isoformat()


def _time_keys(prefix_day: str, prefix_at: str, v: Optional[doctime.When]) -> list[str]:
    if v is None:
        return []
    out = [f"{prefix_day}: {doctime.written_day(v).isoformat()}"]
    if isinstance(v, datetime):
        out.append(f"{prefix_at}: {clip_compose.yaml(_iso_own(v))}")
    return out


def convert(text: str, *, source_name: str, row=None) -> tuple[str, list[tuple[str, str]]]:
    """旧写法 → 剪藏写法。返回 (新文, notes)，notes 是 (类别, 说明) 的列表。
    已是新写法、形状不对的原样返回（notes 里写原因）。row：处理记录里这一条（时间行认不出时用），可以不给。"""
    if is_new_format(text) and "\r" not in text and not text.startswith("\ufeff"):
        return text, [(NEW_ALREADY, "")]
    old, why = parse_old(text)
    if old is None:
        return text, [(AMBIGUOUS if why.startswith(AMBIGUOUS) else SHAPE, why)]
    notes: list[tuple[str, str]] = []

    # 说明行：「- 原文链接：」那行拿掉（带笔记的留着），网址进文件头
    url = ""
    head_lines = old.head.split("\n")
    out_head = []
    seen_link = False
    for ln in head_lines:
        if not seen_link and ln.startswith(LINK_PREFIX) and ln in old.header_items:
            seen_link = True
            url = plain(_value(ln)) if _has_notes(ln) else _value(ln)
            if _has_notes(ln):
                out_head.append(ln)
                notes.append((LINK_WITH_NOTES, ln))
            continue
        out_head.append(ln)
    if not url:
        notes.append((NO_LINK, "没有「- 原文链接：」，正文后面不加「[阅读原文]」"))

    source = next((_value(ln) for ln in old.header_items if ln.startswith("- 来源：")), "") or source_name

    # 时间：文件里写着的两行；认不出再看处理记录；都没有就不写
    entry = _row_entry(row)
    pub, pub_bad = _when(old.header_items, "pub")
    cap, cap_bad = _when(old.header_items, "cap")
    if pub is None and entry and not entry.get("publish_guessed"):
        pub = doctime.entry_published(entry)
    if cap is None and entry:
        cap = doctime.parse(entry.get("captured_at"))
    if pub_bad or cap_bad:
        bad = [ln for ln in old.header_items if doctime.time_line_kind(ln) and doctime.parse(_value(ln)) is None]
        notes.append((TIME_UNREAD, "；".join(bad) + ("（用了处理记录里的）" if (pub_bad and pub) or (cap_bad and cap) else "")))

    summary, tldr, first = _tldr_line(old.summary)
    if not tldr:
        notes.append((NO_TLDR, first.strip() or "小结是空的"))

    fm = ["---", f"title: {clip_compose.yaml(plain(old.title))}", f"source: {clip_compose.yaml(source)}",
          f"url: {clip_compose.yaml(url)}"]
    fm += _time_keys("published", "published_at", pub)
    fm += _time_keys("clipped", "clipped_at", cap)
    if tldr:
        fm.append(f"tldr: {clip_compose.yaml(tldr)}")
    fm += old.front[1:-1]   # 原有的文件头行原样放在最后（星标、稍后再读，同 clip_capture._keep_flags；空行、多行值也照留）
    fm.append("---")

    head = "\n".join(out_head).lstrip("\n")
    parts = ["\n".join(fm), "\n\n", head, NEW_SUMMARY_HEAD, summary, NEW_BODY_HEAD, "\n", old.original]
    if url:
        parts.append(f"\n\n[阅读原文]({url})\n")
    else:
        parts.append("\n")
    if old.tail:
        parts += ["\n", old.tail]
    new = "".join(parts)
    if not new.endswith("\n") and text.endswith("\n"):
        new += "\n"

    # 原文里有别的「## 」行：旧的阅读页按「## 原文」一节到下一个「## 」为止，转换后整段都算正文
    if track_translate.original_section(text) != old.original.strip():
        heads = [ln for ln in old.original.split("\n") if ln.startswith("## ")]
        notes.append((ODD_HEADINGS, "、".join(heads[:3]) or "正文边界跟旧的不一样"))
    return new, notes


# ---------------------------------------------------------------- 写入前核对

def _note_items(text: str) -> Counter:
    """读书笔记里的划线条目：(划的字, 批注) 的多重集合。小节名不比（「小结」换成了「摘要」）。"""
    return Counter((it["mark"], tuple(it["notes"])) for it in annotations.reading_note(text)["items"])


def lost_reading_notes(old: str, new: str) -> int:
    """旧的读书笔记里有、新的里没有的划线条目有几条（annotations.reading_note）。"""
    return sum((_note_items(old) - _note_items(new)).values())


def _new_body_at(new: str) -> int:
    """新写法「## 正文」标题和后面那个空行之后的位置；没有返回 -1。"""
    i = new.find(NEW_BODY_HEAD + "\n")
    return -1 if i < 0 else i + len(NEW_BODY_HEAD) + 1


def _marks(text: str) -> Counter:
    return Counter(m.group(0) for m in annotations.MARK_RE.finditer(text))


def _new_parts(new: str) -> tuple[str, str]:
    """新写法的 (说明行部分, 摘要正文)：文件头后面到「## 摘要」，「## 摘要」到「## 正文」。"""
    front, _ = doctime.split_front(new)
    off = len("\n".join(front)) + 1 if front else 0
    body = new[off:]
    s = body.find(NEW_SUMMARY_HEAD)
    b = body.find(NEW_BODY_HEAD, s + 1) if s >= 0 else -1
    if s < 0 or b < 0:
        return "", ""
    return body[:s], body[s + len(NEW_SUMMARY_HEAD):b]


def check(old: str, new: str) -> list[str]:
    """写入前逐篇核对（§4.2）。返回没过的几条，空表就是过了。"""
    bad: list[str] = []
    if _marks(old) != _marks(new):
        lost = _marks(old) - _marks(new)
        extra = _marks(new) - _marks(old)
        bad.append(f"划线变了（少了 {sum(lost.values())} 处，多了 {sum(extra.values())} 处）")
    if annotations.note_defs(old) != annotations.note_defs(new):
        bad.append("批注定义变了")
    if annotations.reflection(old) != annotations.reflection(new):
        bad.append("读后感变了")
    if annotations.is_starred(old) != annotations.is_starred(new):
        bad.append("星标变了")
    if annotations.later_value(old) != annotations.later_value(new):
        bad.append("稍后再读变了")
    parsed, why = parse_old(old)
    if parsed is None:
        bad.append(f"旧文拆不开：{why}")
        return bad
    # 正文逐字相同（第一行行首的缩进也算）：「## 正文」和空行后面紧跟着旧正文，再后面是文末链接或结尾
    at = _new_body_at(new)
    rest = new[at + len(parsed.original):] if at >= 0 and new.startswith(parsed.original, at) else None
    if rest is None or not (rest.startswith("\n\n[阅读原文](") or rest == "\n"
                            or (parsed.tail and rest == "\n\n" + parsed.tail)):
        bad.append("正文跟旧的「## 原文」不是逐字相同")
    # 共用的 body_of（补翻译、重写摘要都靠它）认出的正文也得是这一段（它两头去空白）
    if clip_compose.body_of(new) != parsed.original.strip():
        hazard = "；没有「[阅读原文]」时 body_of 会把后面的以前的划线、读后感、批注定义也算进正文" \
            if parsed.tail and "\n[阅读原文](" not in new else ""
        bad.append("正文跟旧的「## 原文」不一样" + hazard)
    old_front, new_front = parsed.front[1:-1], doctime.split_front(new)[0][1:-1]
    if old_front and new_front[-len(old_front):] != old_front:
        bad.append("原有的文件头行没有原样留着")
    head, summary = _new_parts(new)
    want_summary, _tldr, _first = _tldr_line(parsed.summary)
    if summary != want_summary:
        bad.append("摘要跟旧的「## 小结」不一样")
    want_head = "\n".join(ln for ln in parsed.head.split("\n")
                          if not (ln.startswith(LINK_PREFIX) and ln in parsed.header_items and not _has_notes(ln)))
    if head.lstrip("\n") != want_head.lstrip("\n"):
        bad.append("标题和说明行变了（除了「- 原文链接：」那行）")
    again, _n = convert(new, source_name="")
    if again != new:
        bad.append("再转一次结果不一样")
    lost = lost_reading_notes(old, new)
    if lost:
        bad.append(f"读书笔记少了 {lost} 条划线")
    if annotations.reading_note(old)["loose"] != annotations.reading_note(new)["loose"]:
        bad.append("读书笔记里没挂在划线上的批注变了")
    return bad


# ---------------------------------------------------------------- 手机上按剪藏整理显示（ClipTidy）

# 同手机 MarkAnchor.swift 的 tidyBlankRE、tidyHeadRE：剪藏显示时只含「/」「-」「01.」这类的行当空行，
# 「①…」短行（不以「。」结尾）当小标题，都不能划线、取消划线、加批注
TIDY_BLANK_RE = re.compile(r"^(/|[-*+]|\d{1,3}[.)]|\d{1,2}\s*/\s*\d{1,2})$")
TIDY_HEAD_RE = re.compile(r"^[①-⑳]\s*\S.{0,28}$")
_TIDY_STRIP = " \t\u3000\u00a0\u2060\u200b\u200c\u200d\ufeff"


def tidy_lines(new: str) -> list[tuple[str, bool]]:
    """转换后的一篇里会被手机当空行或小标题的行：[(行, 带划线)]。只看「## 摘要」以后。"""
    i = new.find(NEW_SUMMARY_HEAD)
    if i < 0:
        return []
    out = []
    for ln in new[i + 1:].split("\n"):
        t = ln.strip(_TIDY_STRIP).replace("****", "").strip(_TIDY_STRIP)
        if not t:
            continue
        if TIDY_BLANK_RE.match(t) or (TIDY_HEAD_RE.match(t) and not t.endswith("。")):
            out.append((ln, bool(annotations.MARK_TEXT_RE.search(ln))))
    return out
