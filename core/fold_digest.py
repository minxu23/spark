"""折叠组的综述（docs/方案-Spark智能体与折叠综述.md 第 1.3、2 节）：点开一个折叠组时，智能体给这一组写的几段话、主题分组和每篇一句话。

存在笔记库的 Spark/.fold-digests/<rule_id>.json（一条折叠规则一个文件，点开头的文件夹，Obsidian 里看不到）：

    {"version": 1, "rule_id": "0123456789ab", "rule_name": "a16z 投资短讯",
     "members": [相对 Spark/ 的路径，NFC，按路径排序],
     "summary": ["第一段", "第二段"],
     "themes": [{"name": "主题", "paths": [路径, …]}],
     "blurbs": {路径: "一句话"},
     "written_at": 秒（整数）, "written_by": "mac" | "iphone" | "ipad"}

成员（members）的确切规则，手机算成员时要一模一样，不然两边互相把对方写的当过期：
- 范围是整个笔记库里 core/tag_organize._entries 认的条目（剪藏、论文、播客、演讲、信息文章），不是哪一页列表
  （Mac「最新」只有 200 行）；随手记（笔记/）、简报、报告不算成员，哪怕列表里它们也被这条规则折叠了；
- 一期节目（几个文件）算一篇，路径是它的主文件（_entries 给的 path，跟 /read/api/items 那一行的 id 一样）；
- 一篇归哪组：organize_rules.row_entry + fold_of（命中几条规则时归第一条）；
- 路径相对 Spark/，按 NFC 比。
过期：现在的成员集合跟文件里的 members 不一样（is_stale）。打开时重写，不在后台自动跑。
文件没了、坏了、版本更高、rule_id 对不上：当没有综述（load 返回 None）。写的时候坏文件先挪开（core/tag_chats.update_store），不删。

手机（apps/mobile-ios）用同一份提示词和同一套规则自己生成，下面这些要两边逐字一致：

给模型的输入（build_prompt）：
- 成员按日期从新到旧排，日期一样按路径升序，没有日期的排最后；取前 MAX_ITEMS 篇，从 1 开始编号。
- 每篇一段，写法是 ITEM_FORMAT：编号、日期（YYYY-MM-DD，没有写「日期不详」）、标题（空白压成一个空格，最多 TITLE_CHARS 字；
  空的用路径）、
  摘要（tldr_of：文件头的 tldr；没有就用「## 摘要」或「## 小结」一节，再没有就用文件头后面的正文；去掉标题行、
  「- 来源：」这类元信息行、图片、「**」，空白压成一个空格，最多 TLDR_CHARS 字；都没有写「（没有摘要）」）。
- 段与段之间空一行。加上下一段会让文章部分超过 INPUT_MAX_CHARS 字，就到此为止（至少放 1 篇），后面的不给模型。
- PROMPT 里的 {group} {count} {shown} {first} {last} {items} 一次替换（一个正则一遍扫，替换进去的字里再出现这些记号也不再换）：
  group 是组名；count 是成员总数；shown 是给了模型几篇；first、last 是全部成员里最早、最晚的日期（都没有日期写「不详」）。

模型回 JSON：{"summary": [...], "themes": [{"name", "items": [编号...]}], "blurbs": {"编号": "一句话"}}。
解析（parse_reply）：
- 回复可以整个包在一个 ```json 代码块里；除此之外必须就是一个 JSON 对象，不然算失败。
- summary：字符串列表（给的是一段字符串就按空行分段）；每段去首尾空白、空白压成一个空格，空段丢掉，最多 SUMMARY_MAX 段，
  每段最多 PARAGRAPH_CHARS 字。一段都没有算失败。
- themes：编号认整数和全是数字的字符串；不在 1..shown 里的丢掉；一篇出现几次只认第一次；主题名空白压成一个空格、
  最多 THEME_NAME_CHARS 字，空名的主题整个当没有（它的文章进「其他」）；名字是「其他」的主题并进最后的「其他」；
  去掉无效编号后空了的主题丢掉；超过 MAX_THEMES 个，多出来的主题里的文章进「其他」。
- 没被分到的（含没给模型的那些）按成员的排序（从新到旧）进「其他」，「其他」有文章时放在最后一个。
- blurbs：键是编号（字符串或整数都认），值去掉开头重复的标题和标点，空白压成一个空格，再过 cut_blurb。
  没给、没给模型的，用摘要（tldr_of）过 cut_blurb。
  cut_blurb：不超过 BLURB_CHARS 字原样；超了先取前 BLURB_CHARS 字，截到其中最后一个句末标点（BLURB_ENDS：中文「。！？；」
  任何位置都算；英文「.!?」后面紧跟空白或正好是原文末尾才算，免得断在 3.5、e.g. 里），截到的标点保留；
  一个都没有就取前 BLURB_CHARS - 1 字，末尾加「…」。

显示（不改数据）：shared_prefix(titles) 算一组标题的共同前缀，/read/api/fold 回包带 prefix，页面上行标题去掉它。
读回别的设备写的文件（normalize）：同样的修补，只是按路径而不是编号：不在 members 里的路径丢掉，漏掉的进「其他」。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import unicodedata
from typing import Callable, Optional

from core import tag_chats, vault

DIRNAME = ".fold-digests"
VERSION = 1
WRITERS = ("mac", "iphone", "ipad")
OTHER = "其他"
MAX_ITEMS = 60            # 最多给模型几篇（最新的）
TITLE_CHARS = 200
TLDR_CHARS = 400          # 每篇的摘要最多几个字
INPUT_MAX_CHARS = 30000   # 文章部分合计最多几个字
SUMMARY_MAX = 3
PARAGRAPH_CHARS = 800
MAX_THEMES = 6            # 不算「其他」
THEME_NAME_CHARS = 20
BLURB_CHARS = 60          # 一句话最多几个字（提示词要求 40 字以内；超了按句末标点截，见 cut_blurb）
BLURB_ENDS_CJK = "。！？；"
BLURB_ENDS_LATIN = ".!?"
PREFIX_MIN_ITEMS = 3      # shared_prefix：至少几篇
PREFIX_SHARE = 0.7        # shared_prefix：至少多少比例的标题以它开头
PREFIX_MIN_WORDS = 2      # shared_prefix：前缀至少几个词，或者
PREFIX_MIN_CJK = 4        # 至少几个汉字
NO_TLDR = "（没有摘要）"
NO_DATE = "日期不详"
ITEM_FORMAT = "[{n}]｜{date}｜{title}\n摘要：{tldr}"

Ask = Callable[..., str]


class DigestError(ValueError):
    pass


class DigestBusy(DigestError):
    """同一组已经在写了。"""


# ---------------------------------------------------------------- 提示词（手机端逐字照抄）

PROMPT = """你给 Spark 笔记库里的一组文章写综述。这一组叫「{group}」，是用户定的折叠规则收在一起的，共 {count} 篇，下面列出最新的 {shown} 篇，日期从 {first} 到 {last}。你只看得到每篇的编号、日期、标题和摘要，看不到全文。

每次只输出一个 JSON 对象，不写别的字（不写解释，不加代码块）：
{"summary": ["第一段", "第二段"], "themes": [{"name": "主题名", "items": [1, 2]}], "blurbs": {"1": "一句话", "2": "一句话"}}

要求：
1. summary：2 到 3 段纯文字，不用 Markdown，不加标题。第一段说这一组有多少篇、时间跨度、主要讲哪几个方向；后面一两段说值得注意的文章或变化，提到某篇时写它的名字。不要写哪些读过、哪些没读，程序会另外算。
2. themes：把下面的文章分成 3 到 6 个主题，每篇只放进一个主题，用编号表示。主题名不超过 12 个字，说清楚这类文章讲什么。实在归不进去的放进名为「其他」的主题。文章少于 6 篇时可以只分 1 到 2 个主题。
3. blurbs：每篇一句话，键是编号（写成字符串），说这篇讲了什么。不要重复这篇的名字（标题、公司名、产品名已经显示在这一句上面），也不要写这一组共同的来源或发起方（比如每篇都是同一家机构发的，就不要每句都以这家机构开头），直接说这篇讲的东西本身。好的写法：「把企业里的短信和 iMessage 接进客服系统。」不好的写法：「某机构领投某公司的 B 轮，看好它……」。用中文，只写一句，以句号结尾，不超过 40 个字。
4. 只根据下面给的标题和摘要写，不要编造数字、金额、人名和日期。拿不准就写得概括一些。
5. 用中文写。公司名、产品名、人名保留原文。

文章（编号｜日期｜标题，下一行是摘要）：
{items}
"""


# ---------------------------------------------------------------- 小工具

def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _flat(s, limit: int = 0) -> str:
    t = re.sub(r"\s+", " ", s if isinstance(s, str) else "").strip()
    return t[:limit] if limit else t


def _day(d) -> str:
    return d[:10] if isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d[:10] or "") else ""


def _order(members: list[dict]) -> list[dict]:
    """从新到旧；日期一样按路径升序；没有日期的排最后。"""
    out = sorted(members, key=lambda m: m["id"])
    out.sort(key=lambda m: m.get("date") or "", reverse=True)
    return out


_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
SUMMARY_HEADINGS = ("摘要", "小结")   # 「## 摘要」「## 小结」一节
META_LINE_RE = re.compile(r"^- (来源|发布时间|收录时间|原文链接|所属节目|所属会议|作者|链接)[：:]")


def tldr_of(text: str) -> str:
    """一篇的摘要：文件头的 tldr；没有就用第一个「## 摘要」或「## 小结」一节（到下一个「## 」为止），再没有就用文件头后面的正文。
    去掉「#」开头的标题行、「- 来源：」这类元信息行（META_LINE_RE）、图片和「**」，空白压成一个空格，最多 TLDR_CHARS 字。"""
    from core import clips
    t = clips.frontmatter(text).get("tldr")
    if isinstance(t, str) and t.strip():
        return _flat(t, TLDR_CHARS)
    body = text
    if body.startswith("---\n"):
        end = body.find("\n---\n", 4)
        body = body[end + 5:] if end >= 0 else body
    m = re.search(r"^## (?:" + "|".join(SUMMARY_HEADINGS) + r")[ \t]*$", body, re.M)
    if m:
        nxt = re.search(r"^## ", body[m.end():], re.M)
        body = body[m.end():m.end() + nxt.start()] if nxt else body[m.end():]
    lines = [ln for ln in body.split("\n") if not ln.lstrip().startswith("#") and not META_LINE_RE.match(ln.strip())]
    return _flat(_IMG_RE.sub("", "\n".join(lines)).replace("**", ""), TLDR_CHARS)


def _read_head(root: str, rel: str, n: int = 16384) -> str:
    try:
        with open(os.path.join(root, vault.SPARK_DIRNAME, *rel.split("/")), encoding="utf-8", errors="replace") as f:
            return f.read(n)
    except OSError:
        return ""


# ---------------------------------------------------------------- 成员

def find_rule(rule_id: str, root: str = "") -> Optional[dict]:
    from core import organize_rules
    return next((r for r in organize_rules.load(root) if r["id"] == rule_id), None)


def members(rule_id: str, root: str = "") -> list[dict]:
    """现在归进这一组的文章：[{id（相对 Spark/，NFC）, title, date（YYYY-MM-DD 或空）, tldr, type, source, files}]，从新到旧。
    规则见文件开头「成员」。files：这一篇的全部文件（相对 Spark/；一期节目有几个，别的就是 id 一个），判断读没读过用。
    没有这条规则：空列表。"""
    from core import organize_rules, tag_organize
    root = root or vault.vault_root()
    rules = organize_rules.load(root)
    if not any(r["id"] == rule_id for r in rules):
        return []
    lib = tag_organize._library(root)
    out = []
    for e in lib["entries"]:
        hit = organize_rules.fold_of(organize_rules.row_entry(e["path"], e["title"], e["source"], e.get("url") or "", bool(e.get("paid"))), rules)
        if hit and hit["id"] == rule_id:
            out.append({"id": nfc(e["path"]), "title": e["title"] or "", "date": _day(e.get("date")),
                        "tldr": tldr_of(_read_head(root, e["path"])), "type": e["type"], "source": e["source"] or "",
                        "files": [nfc(p) for p in (e.get("paths") or [e["path"]])]})
    return _order(out)


def is_stale(digest: Optional[dict], member_ids) -> bool:
    """成员集合变了（或者没有综述）就算过期。"""
    if not digest:
        return True
    return set(digest.get("members") or []) != {nfc(m) for m in member_ids}


# ---------------------------------------------------------------- 提示词、解析

def _fill(template: str, fill: dict[str, str]) -> str:
    return re.sub("|".join(re.escape(k) for k in fill), lambda m: fill[m.group(0)], template)


def select(ordered: list[dict]) -> tuple[list[dict], str]:
    """给模型的那几篇（从新到旧的前 MAX_ITEMS 篇，文章部分不超过 INPUT_MAX_CHARS 字，至少 1 篇）和拼好的文章部分。"""
    shown, blocks, total = [], [], 0
    for m in ordered[:MAX_ITEMS]:
        block = ITEM_FORMAT.format(n=len(shown) + 1, date=m.get("date") or NO_DATE,
                                   title=_flat(m.get("title"), TITLE_CHARS) or m["id"],
                                   tldr=_flat(m.get("tldr"), TLDR_CHARS) or NO_TLDR)
        add = len(block) + (2 if blocks else 0)
        if shown and total + add > INPUT_MAX_CHARS:
            break
        shown.append(m)
        blocks.append(block)
        total += add
    return shown, "\n\n".join(blocks)


def build_prompt(group: str, ordered: list[dict]) -> tuple[str, list[dict]]:
    """(提示词, 给了模型的那几篇)。ordered：全部成员，已按 _order 排好。"""
    shown, items = select(ordered)
    days = sorted(m["date"] for m in ordered if m.get("date"))
    fill = {"{group}": _flat(group), "{count}": str(len(ordered)), "{shown}": str(len(shown)),
            "{first}": days[0] if days else "不详", "{last}": days[-1] if days else "不详", "{items}": items}
    return _fill(PROMPT, fill), shown


_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n(.*)\n[ \t]*```", re.S)


def _json_object(text: str) -> dict:
    s = str(text or "").strip()
    m = _FENCE_RE.fullmatch(s)
    if m:
        s = m.group(1).strip()
    if not (s.startswith("{") and s.endswith("}")):
        raise DigestError("模型回的不只是一个 JSON 对象")
    try:
        obj = json.loads(s)
    except ValueError:
        raise DigestError("模型回的 JSON 解析不出来") from None
    if not isinstance(obj, dict):
        raise DigestError("模型回的不是 JSON 对象")
    return obj


def _summary(raw) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"\n\s*\n", raw)
    if not isinstance(raw, list):
        return []
    return [p for p in (_flat(x, PARAGRAPH_CHARS) for x in raw if isinstance(x, str)) if p][:SUMMARY_MAX]


def _repair_themes(themes: list[tuple[object, list[str]]], order: list[str]) -> list[dict]:
    """themes：[(主题名, [路径])]，路径已经只剩 order 里有的。按文件开头说的规则修补，返回 [{name, paths}]。"""
    allowed = set(order)
    seen: set[str] = set()
    out: list[dict] = []
    other: list[str] = []
    for name, paths in themes:
        keep = []
        for p in paths:
            if p in allowed and p not in seen:
                seen.add(p)
                keep.append(p)
        n = _flat(name, THEME_NAME_CHARS)
        if not keep:
            continue
        if not n or n == OTHER or len(out) >= MAX_THEMES:
            other += keep
            continue
        out.append({"name": n, "paths": keep})
    other_set = set(other)
    other += [p for p in order if p not in seen and p not in other_set]
    if other:
        out.append({"name": OTHER, "paths": other})
    return out


def cut_blurb(text, limit: int = BLURB_CHARS) -> str:
    """一句话截到 limit 字以内，尽量断在句末标点上（规则见文件开头）。"""
    b = _flat(text)
    if len(b) <= limit:
        return b
    head = b[:limit]
    end = -1
    for i, c in enumerate(head):
        if c in BLURB_ENDS_CJK or (c in BLURB_ENDS_LATIN and (i + 1 == len(b) or b[i + 1].isspace())):
            end = i
    if end >= 0:
        return head[:end + 1]
    return head[:limit - 1] + "…"


def _clean_blurb(text, title: str) -> str:
    b = _flat(text)
    t = _flat(title)
    if t and b.casefold().startswith(t.casefold()):
        b = b[len(t):].lstrip(" ：:，,、—-–|｜")
    return cut_blurb(b)


def _num(v) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"\d{1,6}", v.strip()):
        return int(v.strip())
    return None


def parse_reply(text: str, shown: list[dict], ordered: list[dict]) -> dict:
    """模型的回复 → {summary, themes: [{name, paths}], blurbs: {路径: 一句话}}。shown：给了模型的那几篇（编号从 1 起）；
    ordered：全部成员（从新到旧）。回的不是 JSON 对象、summary 一段都没有：抛 DigestError。"""
    obj = _json_object(text)
    summary = _summary(obj.get("summary"))
    if not summary:
        raise DigestError("模型没写综述")
    by_num = {i: m["id"] for i, m in enumerate(shown, 1)}
    raw_themes = obj.get("themes") if isinstance(obj.get("themes"), list) else []
    themes = []
    for t in raw_themes:
        if not isinstance(t, dict) or not isinstance(t.get("items"), list):
            continue
        paths = [by_num[n] for n in (_num(x) for x in t["items"]) if n in by_num]
        themes.append((t.get("name"), paths))
    order = [m["id"] for m in ordered]
    raw_blurbs = obj.get("blurbs") if isinstance(obj.get("blurbs"), dict) else {}
    got: dict[str, str] = {}
    for k, v in raw_blurbs.items():
        n = _num(k)
        if n in by_num and by_num[n] not in got and isinstance(v, str):
            b = _clean_blurb(v, shown[n - 1].get("title") or "")
            if b:
                got[by_num[n]] = b
    blurbs = {}
    for m in ordered:
        b = got.get(m["id"]) or cut_blurb(m.get("tldr"))
        if b:
            blurbs[m["id"]] = b
    return {"summary": summary, "themes": _repair_themes(themes, order), "blurbs": blurbs}


# ---------------------------------------------------------------- 显示：标题的共同前缀（手机照这个函数移植）

_PREFIX_TOKEN_RE = re.compile(r"[^\s：:，,、；;。—|｜\-]+[\s：:，,、；;。—|｜\-]*")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def shared_prefix(titles) -> str:
    """一组标题共同的开头（只用来显示时去掉，不改数据）；没有是空串。
    - 至少 PREFIX_MIN_ITEMS 篇（空标题也算篇数）；
    - 每个标题按 _PREFIX_TOKEN_RE 切成词（一个词连着它后面的空白和中文标点）；候选前缀是前 k 个词拼起来，
      k 从 1 到「词数 - 1」（去掉以后得还剩下字）；
    - 候选要至少 PREFIX_MIN_WORDS 个词，或者含至少 PREFIX_MIN_CJK 个汉字；
    - 以它开头的标题（逐字比，分大小写）不少于篇数 × PREFIX_SHARE；
    - 符合的候选里取最长的（字数一样取先出现的）。"""
    titles = [t if isinstance(t, str) else "" for t in titles]
    n = len(titles)
    if n < PREFIX_MIN_ITEMS:
        return ""
    order: list[str] = []
    for t in titles:
        tokens = _PREFIX_TOKEN_RE.findall(t)
        if "".join(tokens) != t:   # 开头是空白、标点之类：不切
            continue
        for k in range(1, len(tokens)):
            cand = "".join(tokens[:k])
            if (k >= PREFIX_MIN_WORDS or len(_CJK_RE.findall(cand)) >= PREFIX_MIN_CJK) and cand not in order:
                order.append(cand)
    best = ""
    for cand in order:
        hits = sum(1 for t in titles if t.startswith(cand) and len(t) > len(cand))
        if hits >= n * PREFIX_SHARE and len(cand) > len(best):
            best = cand
    return best


# ---------------------------------------------------------------- 存取

def check_rule_id(rule_id) -> str:
    from core import organize_rules
    if not isinstance(rule_id, str) or not organize_rules.RULE_ID_RE.fullmatch(rule_id):
        raise DigestError("规则 id 写法不对")
    return rule_id


def digest_dir(root: str = "") -> str:
    return os.path.join(root or vault.vault_root(), vault.SPARK_DIRNAME, DIRNAME)


def digest_path(rule_id: str, root: str = "") -> str:
    return os.path.join(digest_dir(root), check_rule_id(rule_id) + ".json")


def normalize(data, rule_id: str = "") -> Optional[dict]:
    """文件内容 → 规范的综述；结构不对（不是对象、rule_id 对不上、members 不是路径列表、summary 一段都没有）返回 None。
    themes、blurbs 按路径修补：不在 members 里的丢掉，漏掉的进「其他」。"""
    from core import organize_rules
    if not isinstance(data, dict):
        return None
    rid = data.get("rule_id")
    if not isinstance(rid, str) or not organize_rules.RULE_ID_RE.fullmatch(rid) or (rule_id and rid != rule_id):
        return None
    raw_members = data.get("members")
    if not isinstance(raw_members, list) or not all(isinstance(p, str) and p for p in raw_members):
        return None
    mem = sorted(set(nfc(p) for p in raw_members))
    summary = _summary(data.get("summary"))
    if not summary:
        return None
    themes = []
    for t in data.get("themes") if isinstance(data.get("themes"), list) else []:
        if isinstance(t, dict) and isinstance(t.get("paths"), list):
            themes.append((t.get("name"), [nfc(p) for p in t["paths"] if isinstance(p, str)]))
    raw_blurbs = data.get("blurbs") if isinstance(data.get("blurbs"), dict) else {}
    allowed = set(mem)
    blurbs = {}
    for k, v in raw_blurbs.items():
        if isinstance(k, str) and nfc(k) in allowed and isinstance(v, str) and _flat(v):
            blurbs[nfc(k)] = cut_blurb(v)
    at = data.get("written_at")
    if at is not None and not _ok_time(at):
        return None
    by = data.get("written_by")
    return {"version": VERSION, "rule_id": rid, "rule_name": _flat(data.get("rule_name"), 80),
            "members": mem, "summary": summary, "themes": _repair_themes(themes, mem), "blurbs": blurbs,
            "written_at": int(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0,
            "written_by": by if by in WRITERS else ""}


def load(rule_id: str, root: str = "") -> Optional[dict]:
    """存下的综述；没有、坏了、版本更高、对不上：None。"""
    try:
        data, state = tag_chats.read_store(digest_path(rule_id, root))
    except (OSError, DigestError):
        return None
    if state or data is None:
        return None
    return normalize(data, rule_id)


def save(digest: dict, root: str = "") -> dict:
    """写一份综述（整份换掉）。坏文件先挪开再写，版本更高的不盖（抛 DigestError）。写完排一次同步。返回写下的那份。"""
    d = normalize(digest)
    if d is None:
        raise DigestError("综述的内容不对，没有写")
    path = digest_path(d["rule_id"], root)

    def change(data):
        data.clear()
        data.update(d)
    try:
        tag_chats.update_store(path, change)
    except tag_chats.StoreError as e:
        raise DigestError(str(e)) from e
    try:
        from core import vault_events
        vault_events.notify("fold_digest", "edit")   # 「笔记库变了」：只排同步，手机拿到这份
    except Exception:  # noqa: BLE001
        pass
    return d


MAX_TIME = 2 ** 53          # written_at 最大能是多少（JSON 两边都能精确表示的整数）
FUTURE_SLACK = 600          # 手机交来的 written_at 最多比电脑的「现在」晚这么多秒，晚了压到「现在」


def _ok_time(v) -> bool:
    """written_at 合格：有限的数（不是布尔），0 到 2^53。"""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= MAX_TIME


class _Older(Exception):
    pass


def accept_remote(digest, root: str = "", now: Optional[float] = None) -> dict:
    """手机交来的一份（/api/v1 的 fold_digest 任务）：version 是 1、内容规范、写的设备是 iphone / ipad、这条规则还在，
    并且比电脑上那份新（written_at 更大）才写。written_at 比「现在 + FUTURE_SLACK」晚的压到「现在」。
    比较和写入在同一个 update_store 的回调里做（中间不会插进别的写）。返回 {saved: bool, reason}。内容不对抛 DigestError。"""
    if not isinstance(digest, dict) or type(digest.get("version")) is not int or digest.get("version") != VERSION:
        raise DigestError("综述的版本不对（要 1）")
    d = normalize(digest)
    if d is None or d["written_by"] not in ("iphone", "ipad") or d["written_at"] <= 0:
        raise DigestError("综述的内容不对")
    now = time.time() if now is None else now
    if d["written_at"] > now + FUTURE_SLACK:
        d["written_at"] = int(now)
    if find_rule(d["rule_id"], root) is None:
        return {"saved": False, "reason": "这条折叠规则已经不在了"}

    def change(data):
        cur = normalize(data, d["rule_id"]) if data else None
        if cur and cur["written_at"] >= d["written_at"]:
            raise _Older
        data.clear()
        data.update(d)
    try:
        tag_chats.update_store(digest_path(d["rule_id"], root), change)
    except _Older:
        return {"saved": False, "reason": "电脑上那份更新"}
    except tag_chats.StoreError as e:
        raise DigestError(str(e)) from e
    try:
        from core import vault_events
        vault_events.notify("fold_digest", "edit")
    except Exception:  # noqa: BLE001
        pass
    return {"saved": True, "reason": ""}


# ---------------------------------------------------------------- 生成

def default_ask() -> Optional[Ask]:
    """设置里的模型（core/llm_config）。本地 Ollama 按 core/llm_gate 占闸门，有别的任务在用就报忙。没配好返回 None。"""
    from core import llm as core_llm, llm_config, llm_gate
    try:
        cfg = llm_config.resolve({}, default_backend="api")
    except llm_config.ConfigError:
        return None

    def ask(prompt, max_tokens=4000, timeout=180):
        held = llm_gate.try_hold_for(cfg["backend"], cfg.get("api_base") or "")
        if held is None:
            raise DigestError(llm_gate.BUSY_MESSAGE)
        with held:
            return core_llm.complete(prompt, cfg["backend"], api_key=cfg["api_key"], model=cfg["model"],
                                     api_base=cfg["api_base"], max_tokens=max_tokens, timeout=timeout)
    return ask


_BUSY: set[str] = set()
_BUSY_LOCK = threading.Lock()


def generate(rule_id: str, root: str = "", ask: Optional[Ask] = None, now: Optional[float] = None,
             by: str = "mac") -> dict:
    """现在给这一组写综述（或重写），存下，返回写下的那份。失败（没有这条规则、组里没文章、没配模型、模型没回上来、
    回的不对、写不进去）抛 DigestError，不写文件。同一组正在写：抛 DigestBusy。"""
    check_rule_id(rule_id)
    root = root or vault.vault_root()
    rule = find_rule(rule_id, root)
    if rule is None:
        raise DigestError("没有这条折叠规则（可能已经删掉了）")
    with _BUSY_LOCK:
        if rule_id in _BUSY:
            raise DigestBusy("这一组的综述正在写")
        _BUSY.add(rule_id)
    try:
        ordered = members(rule_id, root)
        if not ordered:
            raise DigestError("这一组现在没有文章")
        prompt, shown = build_prompt(rule["name"], ordered)
        ask = ask or default_ask()
        if ask is None:
            raise DigestError("没配好模型，去设置里填好再用")
        try:
            answer = ask(prompt, max_tokens=4000, timeout=180)
        except DigestError:
            raise
        except Exception as e:  # noqa: BLE001
            raise DigestError(f"模型没回上来：{e}") from e
        parsed = parse_reply(answer, shown, ordered)
        digest = {"version": VERSION, "rule_id": rule_id, "rule_name": rule["name"],
                  "members": sorted(m["id"] for m in ordered), **parsed,
                  "written_at": int(time.time() if now is None else now), "written_by": by}
        return save(digest, root)
    finally:
        with _BUSY_LOCK:
            _BUSY.discard(rule_id)
