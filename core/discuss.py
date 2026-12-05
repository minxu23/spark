"""
复盘里的「讨论」：基于笔记库和云端模型多轮问答。服务端不存会话，每次请求由客户端带上之前的问答。

一轮：用一次小的模型调用把问题（连同前几轮的要点）变成 3 到 6 个检索词 → 全文索引（core/search_index）按「任一词命中」
取片段，同一篇最多 2 个片段、最多 12 篇 → 材料和问题一起交给模型回答，结论后面标材料编号 [n]。
范围限定在一个标签时，只留这个标签下的文章（core/tags.items_for），命中太少就用这个标签下最近几篇的一句话补足。
列全：问题要一份完整清单（「有哪些」「都投了谁」）时，检索词那一步多写一行「列全：是」，改成按标题、来源、一句话、标签
在全库列清单（不按正文命中），新的在前、最多 LIST_MAX 篇，每篇一行，换 list_prompt 让模型逐篇归纳；一篇都没列出来就退回普通找法。
日期：问题里有时间范围时多写一行「日期：起..止」，两种找法都只留这段日期里的文章（没有日期的不要）。
同一篇存了几份（单集小结、整理稿、文字记录、新格式文章）的，按原文链接只留一篇（link_key、doc_link）。
存成复盘：整段讨论写成 output/复盘/复盘_讨论_….md，种类「讨论」，之后照常能划线、继续追问。

手机上同一套提示词和存盘格式（apps/mobile-ios/Spark/DiscussPrompt.swift），tests/test_review_discuss.py 用 swiftc 逐字对照。
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import quote

from core import layout, output_layout, review, search_index, tags, vault

MAX_DOCS = 12           # 材料最多几篇
MAX_PER_DOC = 2         # 同一篇最多留几个片段
SNIPPET_CHARS = 600     # 每个片段截到多长
MAX_TERMS = 6           # 检索词最多几个
MAX_TERM_CHARS = 20     # 一个检索词最长
MAX_HISTORY_TURNS = 6   # 提示词里带最近几轮问答
HISTORY_ANSWER_CHARS = 800
QUERY_TURNS = 3         # 提检索词时带最近几轮
QUERY_ANSWER_CHARS = 200
TAG_MIN_DOCS = 3        # 标签范围内命中少于这么多篇，用最近几篇的一句话补
TAG_FILL_DOCS = 6       # 补到这么多篇
TAG_SEARCH_ROWS = 400   # 标签范围：先多取一些片段再过滤
LIB_SEARCH_ROWS = 80
MAX_QUESTION_CHARS = review.MAX_QUESTION_CHARS
MAX_SAVE_TURNS = 30
MAX_ANSWER_CHARS = 30000
LIST_MAX = 150          # 列全：最多列几篇
LIST_TLDR_CHARS = 80    # 列全：每篇的一句话截到多长
LIST_MAX_TOKENS = 8000  # 列全：回答要逐篇写，给长一些
HEAD_CHARS = 4000       # 找正文里的「- 链接：」只看文件开头这么多字
MAX_SOURCES = LIST_MAX
SKIP_KINDS = ("复盘", "报告", "总览页")   # 不当材料：自己写的报告、复盘越滚越自我引用
NOT_FOUND = "笔记库里没找到相关内容，换个说法试试。"

_SPLIT_CHARS = set(" \t\r\n，,、;；。！!？?：:（）()【】「」《》\"“”")


# ---------------------------------------------------------------- 提示词（手机 DiscussPrompt.swift 逐字一致）

def _cut(text: str, n: int) -> str:
    return review._cut(text, n)


def strip_cites(text: str) -> str:
    """历史回答里的 [n] 是上一轮材料的编号，这一轮的编号重新排，带进提示词只会混淆。"""
    return re.sub(r"\[\d+\]", "", text)


def _turns(history: list[dict], keep: int, chars: int) -> str:
    return "\n\n".join(f"问：{t['q']}\n答：{_cut(strip_cites(t['a']), chars)}" for t in history[-keep:])


def query_prompt(question: str, history: list[dict], today: str) -> str:
    """today：YYYY-MM-DD，模型据此把「今年以来」「最近一个月」换成具体日期。"""
    past = f"\n===== 之前的对话（要点） =====\n{_turns(history, QUERY_TURNS, QUERY_ANSWER_CHARS)}\n" if history else ""
    return f"""我在笔记库里提问。今天是 {today}。请把我最新的问题变成 {MAX_TERMS - 3} 到 {MAX_TERMS} 个检索词，用来在笔记库里全文搜索。

规则：
- 检索词是名词性的短词，每个 2 到 8 个字：人名、公司、产品、技术、概念。英文词和缩写原样写。
- 不写「什么」「怎么样」「为什么」这类疑问词，不写整句话。
- 问题里的「它」「这个」「那家公司」，用之前对话里说到的具体名词代替。
- 同一个意思有常见的另一种写法（中英文、简称全称）时，补一两个。

第一行写检索词：检索词之间用一个空格分开。不写标点，不写解释，不写编号。
下面两行只在用得上时写，用不上就不写：
- 问题要的是一份完整清单（「有哪些」「都投了谁」「列出全部」这类）时，另起一行写：列全：是
  这时检索词只写清单的主体（公司、人名、产品、节目或订阅的名字），不写「投资」「文章」「公司」这类泛泛的词。
- 问题里有时间范围时，另起一行写：日期：起始日期..结束日期
  日期写成 YYYY-MM-DD，起止都要写。「今年以来」是今年 1 月 1 日到今天，「最近一个月」是往前 30 天到今天，「去年」是去年 1 月 1 日到 12 月 31 日。
{past}
===== 我最新的问题 =====
{question}
"""


_LIST_LINE_RE = re.compile(r"^[ \t]*(?:[-*][ \t]*)?列全[ \t]*[:：][ \t]*(.*?)[ \t]*$")
_DATE_LINE_RE = re.compile(r"^[ \t]*(?:[-*][ \t]*)?日期[ \t]*[:：][ \t]*(.*?)[ \t]*$")
_SPAN_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})[ \t]*\.\.[ \t]*([0-9]{4})-([0-9]{2})-([0-9]{2})")


def _valid_day(y: int, m: int, d: int) -> bool:
    """手写的公历日期校验（手机 DiscussPrompt.validDay 同一条，不用各自的日期库，免得边界上两边不一样）。"""
    if not 1 <= m <= 12 or y < 1:
        return False
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return 1 <= d <= days


def parse_reply(raw: str, question: str) -> dict:
    """检索词那一步的回答 → {terms, full, start, end}。
    检索词是第一个不是「列全：」「日期：」的非空行；「列全：是」才算要列全；「日期：YYYY-MM-DD..YYYY-MM-DD」
    格式不对、日期不合法、起大于止，都当没写（start、end 是空串）。用例 tests/fixtures/discuss_query_cases.json，两端对照。"""
    line, full, start, end = None, False, "", ""
    for ln in raw.splitlines():
        if not ln.strip():
            continue
        m = _LIST_LINE_RE.match(ln)
        if m:
            full = full or m.group(1) == "是"
            continue
        m = _DATE_LINE_RE.match(ln)
        if m:
            s = _SPAN_RE.fullmatch(m.group(1))
            if s and not start:
                y1, m1, d1, y2, m2, d2 = (int(x) for x in s.groups())
                a, b = m.group(1)[:10], m.group(1)[-10:]
                if _valid_day(y1, m1, d1) and _valid_day(y2, m2, d2) and a <= b:
                    start, end = a, b
            continue
        if line is None:
            line = ln
    return {"terms": _terms_from(line or "", question), "full": full, "start": start, "end": end}


def parse_terms(raw: str, question: str) -> list[str]:
    return parse_reply(raw, question)["terms"]


def _terms_from(line: str, question: str) -> list[str]:
    """检索词那一行按空格和标点拆成检索词；拆不出来就用问题本身拆（长的一段每 4 个字切一个）。"""
    terms = _clean_terms(_pieces(line))
    if terms:
        return terms
    out = []
    for p in _pieces(question):
        out += [p[i:i + 4] for i in range(0, len(p), 4)] if len(p) > 8 else [p]
    return _clean_terms(out)


def date_span(start: str, end: str) -> str:
    """进度里带的日期范围：「（2026-01-01 到 2026-12-05）」；没有日期筛选是空串。"""
    return f"（{start} 到 {end}）" if start else ""


# ---------------------------------------------------------------- 原文链接（同一篇存了几份的，按它只算一篇）

_URL_RE = re.compile(r"^(?i:https?)://([^/?#\s]+)([^?#\s]*)(\?[^#\s]*)?(#\S*)?$")
_BODY_LINK_RE = re.compile(r"^- (?:链接|原文链接|视频链接)[：:][ \t]*(\S+)", re.M)
_MD_LINK_RE = re.compile(r"^\[[^\]]*\]\((.*)\)$")


def link_key(url: str) -> str:
    """比原文链接用：去掉 # 后面的、utm_* 和 fbclid、gclid、spm 参数、路径末尾的斜杠，主机名小写，http、https 当一样，
    去掉 :80、:443，不是 ASCII 的字按 UTF-8 写成 %XX。认得 <网址> 和 [字](网址) 两种包法。不是 http(s) 网址返回空串。"""
    t = (url or "").strip()
    if t.startswith("<") and t.endswith(">"):
        t = t[1:-1].strip()
    m = _MD_LINK_RE.match(t)
    if m:
        t = m.group(1).strip()
    m = _URL_RE.match(t)
    if not m:
        return ""
    host = m.group(1).lower()
    for p in (":80", ":443"):
        if host.endswith(p):
            host = host[:-len(p)]
    kept = [q for q in (m.group(3) or "")[1:].split("&") if q and not (
        q.split("=", 1)[0].lower().startswith("utm_") or q.split("=", 1)[0].lower() in ("fbclid", "gclid", "spm"))]
    out = f"https://{host}{m.group(2).rstrip('/')}" + (f"?{'&'.join(kept)}" if kept else "")
    return "".join(c if ord(c) < 128 else "".join(f"%{b:02X}" for b in c.encode("utf-8")) for c in out)


def body_link(head: str) -> str:
    """正文开头的「- 链接：」「- 原文链接：」「- 视频链接：」（整理稿、文字记录、老的信息文章没有文件头，链接写在这里）。"""
    m = _BODY_LINK_RE.search(head)
    return m.group(1) if m else ""


def doc_link(front: dict, head: str) -> str:
    """一篇的原文链接（已经 link_key 过）：文件头的 url、链接，没有就看正文开头。都没有是空串（不去重）。"""
    for raw in (front.get("url") or "", front.get("链接") or "", body_link(head)):
        k = link_key(raw)
        if k:
            return k
    return ""


def keep_rank(kind: str) -> int:
    """同一链接有几份时留哪份：数小的优先。剪藏写法 / 新格式的在前，其次单集小结，其次整理稿，最后文字记录。"""
    return {"单集小结": 1, "整理稿": 2, "文字记录": 3}.get(kind, 0)


def _pieces(text: str) -> list[str]:
    out, cur = [], ""
    for ch in text:
        if ch in _SPLIT_CHARS:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def _clean_terms(pieces: list[str]) -> list[str]:
    seen, out = set(), []
    for p in pieces:
        p = p.strip()
        k = p.lower()
        if len(p) < 2 or len(p) > MAX_TERM_CHARS or k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out[:MAX_TERMS]


def material_block(i: int, m: dict) -> str:
    """m：type（剪藏、单集小结…）、source（《标题》（来源，日期））、tldr、snippets。"""
    part = [f"[{i}] {m['type']}　{m['source']}"]
    if m["tldr"]:
        part.append(f"一句话：{m['tldr']}")
    part += [f"摘录：\n{s}" for s in m["snippets"]]
    return "\n".join(part)


def answer_prompt(question: str, history: list[dict], mats: list[dict], tag: str, style: str) -> str:
    scope = f"（范围限定在「{tag}」这个主题下的文章）" if tag else ""
    past = f"\n===== 之前的对话 =====\n{_turns(history, MAX_HISTORY_TURNS, HISTORY_ANSWER_CHARS)}\n" if history else ""
    blocks = "\n".join("\n" + material_block(i, m) for i, m in enumerate(mats, 1))
    return f"""下面是我笔记库里的材料{scope}，以及我们之前的对话。请只根据这些材料，回答我最后的问题。

{style}

这次回答的补充要求（和上面冲突时，以这里为准）：
- 只用材料里写的。材料里没有的，直接说笔记库里没有这方面的内容，不要用常识补，不要编。
- 出处只写材料编号：每条结论后面写 [编号]，比如 [2]；一条结论用了几篇就连着写几个，比如 [1][3]。编号只能用下面材料里有的，不要自己造。
- 不分节，不加标题，用短段落或列表。先给结论，再说依据。
- 材料之间说法不一致的，直接指出来，各自写明出处。
{past}
===== 材料（共 {len(mats)} 篇）=====
{blocks}

===== 我最后的问题 =====
{question}
"""


def list_line(i: int, m: dict) -> str:
    """列全时一篇一行：[n] 种类　《标题》（来源，日期）　一句话：…（截到 LIST_TLDR_CHARS 字），不带摘录。"""
    line = f"[{i}] {m['type']}　{m['source']}"
    tldr = _flat(m["tldr"] or "")
    return f"{line}　一句话：{_cut(tldr, LIST_TLDR_CHARS)}" if tldr else line


def list_prompt(question: str, history: list[dict], mats: list[dict], total: int, tag: str, style: str) -> str:
    """列全时的回答提示词。total：按条件列出的一共几篇（超过 LIST_MAX 时 mats 只有最新的 LIST_MAX 篇）。"""
    scope = f"（范围限定在「{tag}」这个主题下的文章）" if tag else ""
    past = f"\n===== 之前的对话 =====\n{_turns(history, MAX_HISTORY_TURNS, HISTORY_ANSWER_CHARS)}\n" if history else ""
    k = len(mats)
    if total > k:
        count, head = f"这是按条件从笔记库里列出的文章，共 {total} 篇，下面是最新的 {k} 篇。", f"共 {total} 篇，下面是最新的 {k} 篇"
    else:
        count, head = f"这是按条件从笔记库里列出的全部 {k} 篇。", f"共 {k} 篇"
    lines = "\n".join(list_line(i, m) for i, m in enumerate(mats, 1))
    return f"""下面是按条件从我笔记库里列出的文章{scope}，以及我们之前的对话。请只根据这些材料，回答我最后的问题。

{style}

这次回答的补充要求（和上面冲突时，以这里为准）：
- {count}每篇一行，只有种类、出处和一句话。
- 逐篇都要写进回答，不要只挑几篇。可以按主题或时间分组归纳，每条后面写 [编号]。
- 只用材料里写的。材料里没有的，直接说笔记库里没有这方面的内容，不要用常识补，不要编。
- 出处只写材料编号：每条结论后面写 [编号]，比如 [2]；一条结论用了几篇就连着写几个，比如 [1][3]。编号只能用下面材料里有的，不要自己造。
- 不分节，不加标题，用短段落或列表。先给结论，再说依据。
- 材料之间说法不一致的，直接指出来，各自写明出处。
{past}
===== 材料（{head}）=====
{lines}

===== 我最后的问题 =====
{question}
"""


def cited(answer: str, count: int) -> list[int]:
    """回答里写到的材料编号（按第一次出现的先后，去重，只留 1 到 count 的）。"""
    out: list[int] = []
    for m in re.finditer(r"\[(\d+)\]", answer):
        n = int(m.group(1))
        if 1 <= n <= count and n not in out:
            out.append(n)
    return out


# ---------------------------------------------------------------- 找材料

def _origin(rel: str, fields: dict) -> str:
    if fields.get("source"):
        return fields["source"]
    parts = rel.split("/")
    if parts[0] == vault.SPARK_DIRNAME and output_layout.is_reports_path(rel):   # 新布局 Spark/报告/…
        return "简报" if output_layout.is_brief(rel) else "报告"
    if parts[0] == vault.SPARK_DIRNAME and len(parts) > 2:
        # 信息订阅（信息/、信息跟进/）给订阅名；新布局的会议/、播客/ 给节目名（规则在 core/layout）
        if (layout.is_track_dir(parts[1]) or parts[1] in layout.CONTAINERS) and len(parts) > 3:
            return parts[2]
        return parts[1]
    return "报告" if parts[0] == vault.REPORTS_DIRNAME else "笔记库"


def _doc_info(root: str, rel: str, row: dict) -> dict:
    """一篇的标题、来源、日期、一句话：读文件头；读不到就用索引里的。"""
    info = {"path": rel, "title": row.get("title") or rel, "kind": row.get("kind") or "", "date": row.get("date") or "",
            "source": _origin(rel, {}), "tldr": ""}
    try:
        with open(os.path.join(root, *rel.split("/")), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return info
    doc = search_index.parse_doc(rel, text)
    fields = search_index._frontmatter(text)[1]
    info.update(title=doc["title"], kind=doc["kind"], date=doc["date"], tldr=doc["summary"], source=_origin(rel, fields))
    return info


def _material(info: dict, snippets: list[str]) -> dict:
    day = info["date"].replace("-", "")
    src = review._source({"title": info["title"], "show": info["source"], "date": day})
    return dict(info, type=info["kind"], origin=info["source"], source=src, snippets=snippets)


def source_url(rel: str) -> str:
    """阅读页里打开这篇的地址：Spark/ 下的（含新布局的 Spark/报告/）走 /read/f/，老布局 output/ 下的走 /read/r/
    （同 apps/read 的 _url；新布局里老的 /read/r/ 会跳到新地址）。"""
    head, _, tail = rel.partition("/")
    return f"/read/{'r' if head == vault.REPORTS_DIRNAME else 'f'}/{quote(tail)}"


def _in_span(day: str, dates: Optional[tuple[str, str]]) -> bool:
    """没有日期筛选都算；有筛选时只认 YYYY-MM-DD 而且落在起止之间的（没有日期的不要）。"""
    if not dates:
        return True
    return bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day or "")) and dates[0] <= day <= dates[1]


def _front(meta: str) -> dict:
    return search_index._frontmatter(f"---\n{meta}\n---\n")[1] if meta else {}


def _head(root: str, rel: str) -> str:
    try:
        with open(os.path.join(root, *rel.split("/")), encoding="utf-8", errors="replace") as f:
            return f.read(HEAD_CHARS)
    except OSError:
        return ""


def _link_of(root: str, rel: str, meta: str) -> str:
    """这篇的原文链接（link_key 过）：先看索引里的文件头，没有再读文件开头找「- 链接：」。"""
    front = _front(meta)
    return doc_link(front, "") or doc_link({}, _head(root, rel))


def _scope(tag: str, root: str) -> tuple[Optional[set], list[dict]]:
    if not tag:
        return None, []
    hits = tags.items_for(tag, root)
    return {f"{vault.SPARK_DIRNAME}/{h['path']}" for h in hits}, hits


def _rows(root: str, paths: Optional[set] = None) -> dict[str, dict]:
    try:
        return {d["path"]: d for d in search_index.get_index(vault=root).doc_rows(paths)
                if not layout.is_vault_path(d["path"])}   # 保险箱不读
    except search_index.IndexUnavailable as e:
        raise review.ReviewError(f"全文索引还没建好，稍后再试（{e}）") from e


def gather(terms: list[str], tag: str = "", root: str = "", dates: Optional[tuple[str, str]] = None) -> list[dict]:
    """检索词 → 材料（最多 MAX_DOCS 篇，每篇最多 MAX_PER_DOC 个片段，按相关度排）。
    dates：(起, 止)，只留这段日期里的文章；同一原文链接只留相关度最高的一篇。"""
    root = root or vault.vault_root()
    allowed, hits = _scope(tag, root)
    try:
        rows = search_index.get_index(vault=root).search_chunks(
            " ".join(terms), limit=TAG_SEARCH_ROWS if (tag or dates) else LIB_SEARCH_ROWS,
            kinds=[k for k in search_index.KINDS if k not in SKIP_KINDS], mode="any")
    except search_index.IndexUnavailable as e:
        raise review.ReviewError(f"全文索引还没建好，稍后再试（{e}）") from e
    rows = [r for r in rows if not layout.is_vault_path(r["path"])]   # 保险箱不读（索引本来就不收，这里再挡一道）
    docs = _rows(root, {r["path"] for r in rows}) if rows else {}
    order: list[str] = []
    grouped: dict[str, list[dict]] = {}
    dropped: set[str] = set()
    links: set[str] = set()
    for r in rows:
        p = r["path"]
        if p in dropped or (allowed is not None and p not in allowed):
            continue
        if p not in grouped:
            if len(order) >= MAX_DOCS:
                continue
            d = docs.get(p, {})
            key = _link_of(root, p, d.get("meta", "")) if _in_span(d.get("date", ""), dates) else None
            if key is None or (key and key in links):   # 不在日期里，或者同一链接已经有一篇
                dropped.add(p)
                continue
            if key:
                links.add(key)
            order.append(p)
            grouped[p] = []
        if len(grouped[p]) < MAX_PER_DOC:
            grouped[p].append(r)
    mats = [_material(_doc_info(root, p, grouped[p][0]), [_cut(r["text"], SNIPPET_CHARS) for r in grouped[p]]) for p in order]
    if tag and len(mats) < TAG_MIN_DOCS:
        have = set(order) | dropped
        fill = [h for h in hits if f"{vault.SPARK_DIRNAME}/{h['path']}" not in have and h["summary"]]
        fdocs = _rows(root, {f"{vault.SPARK_DIRNAME}/{h['path']}" for h in fill}) if fill else {}
        for h in fill:
            if len(mats) >= TAG_FILL_DOCS:
                break
            rel = f"{vault.SPARK_DIRNAME}/{h['path']}"
            if dates and not _in_span(fdocs.get(rel, {}).get("date", ""), dates):
                continue
            key = _link_of(root, rel, fdocs.get(rel, {}).get("meta", ""))
            if key and key in links:
                continue
            if key:
                links.add(key)
            info = {"path": rel, "title": h["title"], "kind": review.TAG_TYPE_LABELS.get(h["type"], h["type"]),
                    "date": h["date"], "source": h["source"], "tldr": h["summary"]}
            mats.append(_material(info, []))
    return mats


def gather_list(terms: list[str], tag: str = "", root: str = "",
                dates: Optional[tuple[str, str]] = None) -> tuple[list[dict], int]:
    """列全：任一检索词出现在标题、来源（订阅名、节目名）、一句话或标签里的文章（不看正文），
    排除同普通找法，有标签范围时只留标签内的，有日期筛选时只留这段日期里的；同一原文链接只留一篇
    （keep_rank 小的，同级留日期新的）；新的在前。返回（最多 LIST_MAX 篇材料，去重后一共几篇）。
    全从索引的 docs 表取，不读全文；只有文件头里没链接的才读文件开头 HEAD_CHARS 字找链接。"""
    root = root or vault.vault_root()
    low = [t.lower() for t in terms if t]
    if not low:
        return [], 0
    allowed, _ = _scope(tag, root)
    picked = []
    for d in _rows(root).values():
        p = d["path"]
        if d["kind"] in SKIP_KINDS or d["kind"] not in search_index.KINDS:
            continue
        if allowed is not None and p not in allowed:
            continue
        if not _in_span(d["date"], dates):
            continue
        front = _front(d["meta"])
        origin = _origin(p, front)
        hay = "\n".join((d["title"], origin, d["summary"], d["tags"])).lower()
        if not any(t in hay for t in low):
            continue
        picked.append(dict(d, origin=origin, front=front))
    newest = lambda d: (_neg_day(d["date"]), d["path"])
    best: dict[str, dict] = {}
    alone = []
    for d in sorted(picked, key=newest):
        key = doc_link(d["front"], "") or doc_link({}, _head(root, d["path"]))
        if not key:
            alone.append(d)
        elif key not in best or keep_rank(d["kind"]) < keep_rank(best[key]["kind"]):
            best[key] = d
    kept = sorted(alone + list(best.values()), key=newest)
    mats = []
    for d in kept[:LIST_MAX]:
        info = {"path": d["path"], "title": d["title"] or d["path"], "kind": d["kind"], "date": d["date"],
                "source": d["origin"], "tldr": d["summary"]}
        mats.append(_material(info, []))
    return mats, len(kept)


def _neg_day(day: str) -> tuple:
    """新的在前；没有日期的排最后。"""
    return (0, search_index._neg(day)) if day else (1, ())


def _source_row(n: int, m: dict) -> dict:
    return {"n": n, "title": m["title"], "path": m["path"], "kind": m["kind"], "date": m["date"], "source": m["origin"],
            "url": source_url(m["path"])}


# ---------------------------------------------------------------- 一轮问答

def clean_history(raw: Any) -> list[dict]:
    """客户端带来的之前的问答：只收 {q, a} 都是字符串的，最多取最近 MAX_HISTORY_TURNS 轮。格式不对抛 ReviewError。"""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SAVE_TURNS:
        raise review.ReviewError("history 应该是之前的问答列表")
    out = []
    for t in raw:
        if not isinstance(t, dict) or not isinstance(t.get("q"), str) or not isinstance(t.get("a"), str) \
                or len(t["q"]) > MAX_QUESTION_CHARS or len(t["a"]) > MAX_ANSWER_CHARS:
            raise review.ReviewError("history 里每一轮要有 q 和 a，问题不能太长")
        out.append({"q": t["q"].strip(), "a": t["a"].strip()})
    return out[-MAX_HISTORY_TURNS:]


def check_question(question: Any) -> str:
    q = question.strip() if isinstance(question, str) else ""
    if not q or len(q) > MAX_QUESTION_CHARS:
        raise review.ReviewError(f"问题不能是空的，也不能超过 {MAX_QUESTION_CHARS} 字")
    return q


def ask(question: str, history: list[dict], tag: str = "", progress: review.Progress = lambda s: None,
        today: str = "") -> dict:
    """问一个问题。返回 {answer, sources, terms, full, dates}；一篇材料都没找到时不调回答的模型，answer 是 NOT_FOUND。
    列全时先按条件列清单，一篇都没列出来就退回普通找法（full 是 False）。"""
    progress("想检索词")
    today = today or time.strftime("%Y-%m-%d")
    reply = parse_reply(review._llm(query_prompt(question, history, today), max_tokens=300), question)
    terms = reply["terms"]
    dates = (reply["start"], reply["end"]) if reply["start"] else None
    span = date_span(reply["start"], reply["end"])
    out = {"terms": terms, "full": False, "dates": list(dates) if dates else None}
    if reply["full"]:
        progress(f"在笔记库里列出符合条件的文章{span}")
        mats, total = gather_list(terms, tag, dates=dates)
        if mats:
            progress(f"用 {len(mats)} 篇材料写回答")
            answer = review._llm(list_prompt(question, history, mats, total, tag, review._STYLE),
                                 max_tokens=LIST_MAX_TOKENS).strip()
            return dict(out, full=True, answer=answer,
                        sources=[_source_row(n, mats[n - 1]) for n in cited(answer, len(mats))])
    progress(f"在笔记库里找相关内容{span}")
    mats = gather(terms, tag, dates=dates)
    if not mats:
        return dict(out, answer=NOT_FOUND, sources=[])
    progress(f"用 {len(mats)} 篇材料写回答")
    answer = review._llm(answer_prompt(question, history, mats, tag, review._STYLE), max_tokens=4000).strip()
    return dict(out, answer=answer, sources=[_source_row(n, mats[n - 1]) for n in cited(answer, len(mats))])


# ---------------------------------------------------------------- 存成复盘（手机 DiscussPrompt.document 同一个渲染）

def _flat(text: str) -> str:
    return " ".join(text.split())


def short_question(q: str, n: int = 30) -> str:
    q = _flat(q)
    return q if len(q) <= n else q[:n] + "…"


def source_label(s: dict) -> str:
    day = s["date"] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s["date"] or "") else "日期不详"
    inner = f"{s['source']}，{day}" if s["source"] else day
    return f"《{_flat(s['title'])}》（{_flat(inner)}）"


def _source_line(s: dict) -> str:
    label = source_label(s)
    path = s["path"]
    if any(c in path for c in "|[]\n\r") or not path.endswith(".md"):
        return f"- [{s['n']}] {label}"
    return f"- [{s['n']}] [[{path[:-3]}|{label.replace('|', '｜').replace(']', '］')}]]"


def document(turns: list[dict], tag: str, generated: str) -> tuple[str, str, list[str]]:
    """（标题，正文，元信息）：标题用第一问；每一轮是「## 问：…」加回答加出处（出处链到原文）。"""
    title = f"讨论：{short_question(turns[0]['q'])}"
    meta = [f"生成时间：{generated}", f"范围：主题「{tag}」" if tag else "范围：整个笔记库", f"共 {len(turns)} 轮"]
    blocks = []
    for t in turns:
        part = [f"## 问：{_flat(t['q'])}", t["a"].strip()]
        if t["sources"]:
            part.append("出处：\n" + "\n".join(_source_line(s) for s in t["sources"]))
        blocks.append("\n\n".join(part))
    return title, "\n\n".join(blocks), meta


def file_name(first_question: str, stamp: str) -> str:
    """stamp：YYYYMMDDHHmm。日期放最后：书架按文件名里最后一个 8 位数字认日期。"""
    return f"复盘_讨论_{review._safe(short_question(first_question))}_{stamp}.md"


def clean_turns(raw: Any) -> list[dict]:
    """存盘请求里的 turns：{q, a, sources}，结构、长度、路径都要对，不对抛 ReviewError（接口回 400）。"""
    bad = review.ReviewError("turns 的格式不对：每一轮要有 q、a 和 sources")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SAVE_TURNS:
        raise review.ReviewError(f"turns 应该是 1 到 {MAX_SAVE_TURNS} 轮")
    out = []
    for t in raw:
        if not isinstance(t, dict) or not isinstance(t.get("q"), str) or not isinstance(t.get("a"), str):
            raise bad
        q, a, srcs = t["q"].strip(), t["a"].strip(), t.get("sources", [])
        if not q or len(q) > MAX_QUESTION_CHARS or not a or len(a) > MAX_ANSWER_CHARS:
            raise bad
        if not isinstance(srcs, list) or len(srcs) > MAX_SOURCES:
            raise bad
        rows = []
        for s in srcs:
            if not isinstance(s, dict):
                raise bad
            n = s.get("n")
            vals = {k: s.get(k, "") for k in ("title", "path", "kind", "date", "source")}
            if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= LIST_MAX \
                    or not all(isinstance(v, str) for v in vals.values()) or not vals["title"] or not vals["path"] \
                    or any(len(vals[k]) > lim for k, lim in (("title", 300), ("path", 500), ("kind", 20), ("date", 10), ("source", 100))):
                raise bad
            parts = vals["path"].split("/")
            if parts[0] not in (vault.SPARK_DIRNAME, vault.REPORTS_DIRNAME) or not vals["path"].endswith(".md") \
                    or any(not p or p.startswith(".") for p in parts) or any(ord(c) < 32 for c in vals["path"]):
                raise bad
            rows.append(dict(vals, n=n))
        out.append({"q": q, "a": a, "sources": rows})
    return out


_SAVE_LOCK = threading.Lock()


def save(tag: str, turns: list[dict]) -> str:
    """整段讨论存成一篇复盘，返回文件路径。"""
    turns = clean_turns(turns)
    tag = _flat(tag) if isinstance(tag, str) else ""
    if len(tag) > 100:
        raise review.ReviewError("标签太长")
    title, body, meta = document(turns, tag, review.zh_stamp())
    name = file_name(turns[0]["q"], time.strftime("%Y%m%d%H%M"))
    base, n = name[:-3], 1
    with _SAVE_LOCK:   # 查重名和写文件要连在一起：同一分钟两个请求存同一个问题，后到的另起一个名字
        while os.path.exists(os.path.join(review.out_dir(), name)):
            n += 1
            name = f"{base}_{n}.md"
        return review._write("discuss", title, meta, body, name)
