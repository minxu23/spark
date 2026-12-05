"""订阅里定期发布的系列自动折叠：订阅检查写入新文章后，认出「同一个栏目反复发的」那几篇，存成折叠规则，告诉用户，可以撤销。

一个订阅跑一次（apps/summit/tracking.run_batch 写入了新文章之后；第一次抓取也一样）。不在后台定时扫全库。

1. 候选（candidates，纯函数，不调模型）：同一订阅里，标题开头的同一段（英文按词，1–PREFIX_WORDS_MAX 个词；
   含中文的按字，CJK_MIN–CJK_MAX 个字）被至少 MIN_MEMBERS 篇共用。比较时不分大小写，标题开头的引号、括号先去掉。
   - 被更长的开头完全覆盖（成员一模一样）的去掉，只留最长的；
   - 第一个词是泛词（STOP_WORDS、STOP_CJK）的不要；
   - 单个英文词的开头：只有它本身是系列词（Quoting、Devlog……），或者它的成员里至少 2/3 后面紧跟编号、版本、日期
     （「Redis 6.0.0 GA」这种零星几篇不够）才算；公司、产品名（PRODUCT_WORDS）单独一个词一律不算；
   - 第一个词是公司、产品名：只有编号信号不够（「Gemini Robotics 2.5」），还要有系列词或日期。
2. 结构信号（signals，至少一项才交给模型）：
   - numbered：成员里至少 2/3 开头后面紧跟编号、版本号（Devlog 001、0.4a0、#12、第 12 期）；
   - dated：成员里至少 2/3 开头后面带日期（(15 Oct 2026)、2026-10-15、11月3日）；
   - same：成员里至少 2/3 去掉开头后剩下的一样（标题几乎一样）；
   - series_word：开头里有系列词（SERIES_WORDS、SERIES_CJK、第…期）。
3. 模型确认（PROMPT）：一个订阅最多 ASK_MAX 条候选（篇数多的先），一次问完，每条带开头和最多 SAMPLES 个标题；回 JSON，
   is_series 为真且给了组名的才建规则（组名不超过 NAME_MAX 字）。
   - 模型不可用、调用出错：不建、不记，下次再试；
   - 回的解析不出来：记一笔（failed），这个订阅多出 REASK_GROWTH 篇以后才再问；
   - 模型说不是系列的记下来（rejected），成员多出 REASK_GROWTH 篇以后才再问。
4. 规则：{"types": [信息文章], "folder": "信息/<订阅>", "title_contains": 开头（去掉末尾的冒号、竖线、逗号）}，
   走 core/organize_rules.add（规则文件格式不变，手机按 folder 前缀判断，跟电脑一样）。命中篇数按这条规则实际命中的算。
   - 已经有条件一样或覆盖它的规则（标题条件跟它互为子串，并且文件夹条件就是这个订阅或它的上一层，
     或者来源名是这个订阅文件夹名的一部分），或者成员已经全在别的折叠组里：跳过；
   - 一条候选命中这个订阅 MAJORITY 以上的文章：只记成建议，用户点「折叠」才建（不设篇数下限）；
     同一次里自动建的几条合起来到了 MAJORITY 时，让它超出的那条也只建议；
   - 规则已经有 organize_rules.MAX_RULES 条：不问模型。
5. 先查再建：
   - 规则文件在但读不出来、坏了、版本更高、rules 不是列表：这一轮不问模型、不建、不记（没有文件可以建，删光规则时文件还在）；
   - 记录文件读不出来、坏了、版本更高：整次跳过，不挪坏文件；
   - 建了规则以后记录写不进去：把刚建的规则删掉（run、accept 都是），这一轮停下。
6. 记录（设置目录的 series-fold.json，不进笔记库、不同步）。每条带 vault（笔记库根目录的 realpath），只处理当前库的：
   {"version": 1, "auto": [自动建的：id、vault、rule_id、name、where、folder、sub_name、count、first、at、seen],
    "suggested": [只建议的：id、vault、name、where、folder、sub_name、count、first、at],
    "rejected": [模型说不是的：vault、where、folder、count、at],
    "failed": [模型回的解析不出来：vault、folder、total、at],
    "deleted": [用户删掉或拒绝过的：vault、where、folder、at]}
   条件按「文件夹 + 标题开头（不分大小写）」比较（_key），老写法 source_contains 换算成「同一层/<来源名>」。
   用户删掉一条自动建的规则（撤销，或者在别处删掉）：记成删过，同样的条件以后不再自动建、不再建议。
   在别处删掉的，下次读记录（notices、run）时发现规则文件里没了就记成删过（规则文件没有、读不出来时不核对）。
7. 提示（notices）：当前库里自动建的还没看过的、建议还没处理的，给 Mac 列表顶上那一行（apps/read/server.py 的 /api/series-fold）。
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import uuid
from typing import Callable, Optional

from core import tag_chats, vault

Ask = Callable[..., str]

STORE_NAME = "series-fold.json"
MIN_MEMBERS = 3
PREFIX_WORDS_MAX = 5
CJK_MIN, CJK_MAX = 2, 12
SHARE = 2 / 3            # 结构信号：成员里至少这么多篇有
MAJORITY = 0.6
ASK_MAX = 8              # 一个订阅一次最多问几条候选
SAMPLES = 10
NAME_MAX = 16
REASK_GROWTH = 3
KEEP = 200               # 记录里每类最多留多少条（旧的先丢）

STOP_WORDS = frozenset("""
the a an how why what when where who which whose i i'm im my me we we're our us you your it it's its this that these those
is are was were be been do does did can could should would will shall may might must
introducing announcing announcement new on in at of for to from with by and or but not no-one about into over after before
there here so if as all some any more most just now today yesterday tomorrow some one two three let let's lets
""".split())
STOP_CJK = ("如何", "为什么", "为何", "什么", "怎么", "怎样", "我们", "我的", "你的", "一个", "一些", "关于", "这个", "这些",
            "那个", "今天", "昨天", "明天", "如果", "可以", "是否", "谁在", "哪些")
PRODUCT_WORDS = frozenset("""
redis gemini anthropic openai claude chatgpt gpt google apple microsoft meta nvidia deepmind amazon aws azure llama
mistral deepseek qwen grok xai tesla android ios iphone ipad mac macos linux windows python rust go zig swift
javascript typescript node react kubernetes docker github gitlab postgres postgresql sqlite mysql ghostty
""".split())
SERIES_WORDS = frozenset("""
devlog devlogs weekly daily monthly roundup round-up newsletter digest review reviews quoting notes links link
release releases changelog recap update updates til issue episode dispatch bulletin briefing edition week month
""".split())
SERIES_CJK = ("周报", "日报", "早报", "晚报", "周刊", "月报", "速递", "盘点", "快讯", "简报", "月刊")

_CJK = "㐀-䶿一-鿿豈-﫿"
_TOKEN_RE = re.compile(rf"[{_CJK}]|[^\s{_CJK}]+")
_CJK_RE = re.compile(rf"[{_CJK}]")
_LEAD_RE = re.compile(r"^[\s\"'“”‘’「」『』《》〈〉【】\[\(（]+")
_TRAIL_STRIP = " \t:：|｜·,，;；\"”’」』》"
_PUNCT_EDGE = "\"'“”‘’「」『』《》〈〉【】[]()（）:：,，.。!！?？;；|｜·-–—"
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_RE = re.compile(
    rf"\b\d{{1,2}}\s+{_MONTH}\s+\d{{4}}\b|\b{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}\b|\b\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}\b"
    r"|\d{4}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?|\d{1,2}\s*月\s*\d{1,2}\s*日",
    re.IGNORECASE)
_NUM_RE = re.compile(
    r"^(?:(?:#|no\.?|nr\.?|vol\.?|ep\.?|issue|part|week|day)\s*)?v?\d+(?:[.\-]\d+)*[a-z0-9]*\b|^第\s*[\d一二三四五六七八九十百千]+\s*[期篇集回章讲周]",
    re.IGNORECASE)
_SERIES_ISSUE_RE = re.compile(r"第\s*[\d一二三四五六七八九十百千]+\s*期")


class SeriesError(ValueError):
    pass


def _fold(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").casefold()


def _clean_title(t) -> str:
    t = unicodedata.normalize("NFKC", t if isinstance(t, str) else "")
    return _LEAD_RE.sub("", t).strip()


def _tokens(t: str) -> list[re.Match]:
    return list(_TOKEN_RE.finditer(t))


def _word(tok: str) -> str:
    return tok.strip(_PUNCT_EDGE).casefold()


def rule_title(prefix: str) -> str:
    """开头 → 规则的 title_contains：去掉末尾的冒号、竖线、逗号和空白（「Pluralistic:」→「Pluralistic」）。"""
    return prefix.rstrip(_TRAIL_STRIP).strip() or prefix.strip()


def _prefix_ok(prefix: str, k: int, first: str) -> bool:
    if _word(first) in STOP_WORDS:
        return False
    cjk = len(_CJK_RE.findall(prefix))
    if cjk:
        if any(prefix.startswith(w) for w in STOP_CJK):
            return False
        n = len(re.sub(r"\s", "", prefix))
        return CJK_MIN <= n <= CJK_MAX
    return 1 <= k <= PREFIX_WORDS_MAX


def _has_series_word(prefix: str) -> bool:
    words = {_word(m.group()) for m in _TOKEN_RE.finditer(prefix)}
    if words & SERIES_WORDS:
        return True
    return any(w in prefix for w in SERIES_CJK) or bool(_SERIES_ISSUE_RE.search(prefix))


def _rest(title: str, prefix_len: int) -> str:
    return title[prefix_len:].lstrip(_TRAIL_STRIP + "-–—").strip()


def signals(prefix: str, titles: list[str]) -> list[str]:
    """一个开头的结构信号（titles 是以它开头的标题，已经 _clean_title 过）。"""
    n = len(titles)
    if n == 0:
        return []
    rests = [_rest(t, len(prefix)) for t in titles]
    out = []
    if sum(1 for r in rests if _NUM_RE.match(r)) >= n * SHARE:
        out.append("numbered")
    if sum(1 for r in rests if _DATE_RE.search(r)) >= n * SHARE:
        out.append("dated")
    counts: dict[str, int] = {}
    for r in rests:
        counts[_fold(r)] = counts.get(_fold(r), 0) + 1
    if max(counts.values()) >= max(2, n * SHARE):
        out.append("same")
    if _has_series_word(prefix):
        out.append("series_word")
    return out


def candidates(titles: list[str]) -> list[dict]:
    """一个订阅的标题 → 候选：[{prefix, titles, signals}]（signals 空的也列出来，series_scan 要看；
    交给模型的只要 signals 不空的）。按成员多少、开头长短排。"""
    groups: dict[str, dict] = {}
    cleaned = [_clean_title(t) for t in titles]
    for idx, t in enumerate(cleaned):
        toks = _tokens(t)
        if not toks:
            continue
        seen_keys: set[str] = set()
        for k in range(1, len(toks)):          # 去掉开头以后得还剩下字
            end = toks[k - 1].end()
            prefix = t[:end]
            if not toks[k - 1].group().strip(_PUNCT_EDGE):   # 只是标点（「–」「|」）：不在这里断开
                continue
            if _CJK_RE.search(prefix):
                if len(re.sub(r"\s", "", prefix)) > CJK_MAX:
                    break
            elif k > PREFIX_WORDS_MAX:
                break
            if not _prefix_ok(prefix, k, toks[0].group()):
                continue
            key = _fold(rule_title(prefix))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            g = groups.setdefault(key, {"forms": {}, "members": [], "k": k, "cjk": bool(_CJK_RE.search(prefix))})
            g["forms"][prefix] = g["forms"].get(prefix, 0) + 1
            g["members"].append(idx)
    kept = {key: g for key, g in groups.items() if len(g["members"]) >= MIN_MEMBERS}
    # 被更长的开头完全覆盖（成员一模一样）的去掉
    by_members: dict[tuple, list[str]] = {}
    for key, g in kept.items():
        by_members.setdefault(tuple(g["members"]), []).append(key)
    out = []
    for members, keys in by_members.items():
        key = max(keys, key=len)
        g = kept[key]
        prefix = max(g["forms"].items(), key=lambda kv: (kv[1], kv[0]))[0]
        mtitles = [cleaned[i] for i in members]
        sig = signals(prefix, mtitles)
        if _word(_tokens(prefix)[0].group()) in PRODUCT_WORDS and "numbered" in sig \
                and not ({"series_word", "dated"} & set(sig)):
            sig = [x for x in sig if x != "numbered"]   # 「Gemini Robotics 2.5」：产品名后面跟版本号不算系列
        if not g["cjk"] and g["k"] == 1:
            w = _word(prefix)
            strong = "numbered" in sig or "dated" in sig
            if w in PRODUCT_WORDS or not (w in SERIES_WORDS or strong):
                continue
        out.append({"prefix": prefix, "key": key, "members": set(members), "titles": [titles[i] for i in members],
                    "signals": sig})
    # 更长的开头只是在有信号的短开头后面多了几个字、没多出新的信号（「Pluralistic: The」之于「Pluralistic」）：去掉
    out = [c for c in out if not any(
        s is not c and s["signals"] and c["key"].startswith(s["key"]) and len(c["key"]) > len(s["key"])
        and c["members"] <= s["members"] and set(c["signals"]) <= set(s["signals"]) for s in out)]
    for c in out:
        del c["key"], c["members"]
    out.sort(key=lambda c: (-len(c["titles"]), -len(c["prefix"]), c["prefix"]))
    return out


# ---------------------------------------------------------------- 提示词、解析

PROMPT = """你帮 Spark 判断一个订阅里的几组文章是不是定期发布的系列。订阅叫「{sub}」，共 {total} 篇。下面每组是标题开头相同的几篇，给出共同的开头、篇数和一些标题。

系列是指同一个栏目反复发的内容，比如编号的开发日志、周报、格式固定的书评或剧评、引用摘句、版本发布记录。只是讲同一个话题、同一家公司或同一个产品的几篇不算系列。

每次只输出一个 JSON 对象，不写别的字（不写解释，不加代码块）：
{{"groups": [{{"id": 1, "is_series": true, "name": "组名"}}]}}

要求：
1. 每组都要回，id 用下面给的编号。
2. is_series：是系列写 true，不是写 false。
3. name：给这一组起一个中文组名，不超过 16 个字，英文专名可以保留，比如「Ghostty 开发日志」。不是系列时写空字符串。

{groups}
"""

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


def build_prompt(sub_name: str, total: int, cands: list[dict]) -> str:
    blocks = []
    for i, c in enumerate(cands, start=1):
        lines = [f"组 {i}｜开头：{rule_title(c['prefix'])}｜共 {c['count']} 篇"]
        lines += [f"- {t}" for t in c["titles"][:SAMPLES]]
        blocks.append("\n".join(lines))
    return PROMPT.format(sub=sub_name, total=total, groups="\n\n".join(blocks))


def parse_reply(text: str, n: int) -> dict[int, Optional[str]]:
    """模型的回复 → {编号: 组名（是系列）或 None（不是系列）}；没回的编号不在里面。整个回复不对抛 SeriesError。"""
    s = str(text or "").strip()
    m = _FENCE_RE.search(s)
    if m:
        s = m.group(1).strip()
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b < a:
        raise SeriesError("模型回的不是 JSON 对象")
    try:
        obj = json.loads(s[a:b + 1])
    except ValueError:
        raise SeriesError("模型回的 JSON 解析不出来") from None
    groups = obj.get("groups") if isinstance(obj, dict) else None
    if not isinstance(groups, list):
        raise SeriesError("模型回的 JSON 里没有 groups")
    out: dict[int, Optional[str]] = {}
    for g in groups:
        if not isinstance(g, dict):
            continue
        gid = g.get("id")
        if isinstance(gid, str) and gid.strip().isdigit():
            gid = int(gid.strip())
        if not isinstance(gid, int) or isinstance(gid, bool) or not 1 <= gid <= n:
            continue
        if g.get("is_series") is True:
            name = re.sub(r"\s+", " ", g.get("name") or "").strip() if isinstance(g.get("name"), str) else ""
            if name:
                out[gid] = name[:NAME_MAX]
        elif g.get("is_series") is False:
            out[gid] = None
    return out


# ---------------------------------------------------------------- 记录

def store_path() -> str:
    return os.path.join(tag_chats.settings_dir(), STORE_NAME)


def vault_key(root: str = "") -> str:
    return os.path.realpath(root or vault.vault_root())


def _list(data: dict, key: str, vk: Optional[str] = None) -> list[dict]:
    """记录里的一类；给了 vk 只要这个笔记库的。"""
    raw = data.get(key)
    rows = [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
    if key != "failed":
        rows = [x for x in rows if isinstance(x.get("where"), dict)]
    return rows if vk is None else [x for x in rows if x.get("vault") == vk]


def _load_store() -> tuple[dict, bool]:
    """(记录, 能不能用)。没有文件：({}, True)。读不出来、坏了、版本更高：({}, False)。"""
    try:
        data, state = tag_chats.read_store(store_path())
    except OSError:
        return {}, False
    if state:
        return {}, False
    return (data or {}), True


def _read() -> dict:
    return _load_store()[0]


def _update(change) -> None:
    try:
        tag_chats.update_store(store_path(), change)
    except tag_chats.StoreError as e:
        raise SeriesError(str(e)) from e


def _key(where: dict, folder: str = "") -> tuple[str, str]:
    """条件 → (文件夹, 标题开头)，比较「是不是同一个条件」用。老写法 source_contains 换算成「folder 那一层/<来源名>」。"""
    f = where.get("folder") if isinstance(where.get("folder"), str) else ""
    if not f and isinstance(where.get("source_contains"), str):
        top = (folder or "信息/x").split("/")[0]
        f = f"{top}/{where['source_contains'].strip()}"
    t = where.get("title_contains") if isinstance(where.get("title_contains"), str) else ""
    if not t and where.get("paid") is True:
        t = PAID_KEY   # 付费文章那条自己的键：不跟这个文件夹里的标题规则互相认成一样
    return (_fold(f.strip("/")), _fold(t.strip()))


PAID_KEY = "\x00paid"   # 标题里不会有 NUL


def _same_rec(rec: dict, where: dict, folder: str) -> bool:
    return _key(rec["where"], rec.get("folder") or folder) == _key(where, folder)


def _rules_state(root: str) -> Optional[list]:
    """规则文件现在能不能放心改：没有文件返回 []；文件在、状态正常、rules 是列表返回那份列表；否则 None。"""
    from core import organize_rules
    try:
        raw, state = tag_chats.read_store(organize_rules.rules_path(root))
    except OSError:
        return None
    if raw is None and not state:
        return []
    if state or not isinstance(raw, dict) or not isinstance(raw.get("rules"), list):
        return None
    return raw["rules"]


def _reconcile(data: dict, vk: str, rule_ids: set[str], now: float) -> bool:
    """这个库里自动建的规则在规则文件里没了（用户在别处删掉的）：挪进 deleted。改了返回 True。"""
    auto = _list(data, "auto")
    gone = [a for a in auto if a.get("vault") == vk and a.get("rule_id") not in rule_ids]
    if not gone:
        return False
    data["auto"] = [a for a in auto if a not in gone]
    data["deleted"] = (_list(data, "deleted") + [{"vault": vk, "where": a["where"], "folder": a.get("folder") or "",
                                                  "at": now} for a in gone])[-KEEP:]
    return True


def reconcile(root: str = "", now: Optional[float] = None) -> None:
    """规则文件没有、坏了、版本更高、读不出来（库没挂上）：不核对，免得把自动记录全当成用户删了。记录文件不能用时也不核对。"""
    from core import organize_rules
    now = time.time() if now is None else now
    root = root or vault.vault_root()
    vk = vault_key(root)
    try:
        raw, state = tag_chats.read_store(organize_rules.rules_path(root))
    except OSError:
        return
    if raw is None or state or not isinstance(raw.get("rules"), list):
        return
    data, ok = _load_store()
    if not ok:
        return
    ids = {r["id"] for r in organize_rules.load(root)}
    if any(a.get("rule_id") not in ids for a in _list(data, "auto", vk)):
        _update(lambda d: _reconcile(d, vk, ids, now))


# ---------------------------------------------------------------- 跑一个订阅

def _sub_rows(lib: dict, folder_rel: str) -> list[dict]:
    """这个订阅文件夹（相对 Spark/）里的文章 → core/organize_rules.row_entry 的条目，带 date（排样例用）。"""
    from core import organize_rules
    out = []
    for e in lib["entries"]:
        if e["path"].startswith(folder_rel + "/"):
            row = organize_rules.row_entry(e["path"], e["title"], e["source"], e.get("url") or "", bool(e.get("paid")))
            row["date"] = e.get("date") or ""
            out.append(row)
    out.sort(key=lambda r: r["date"], reverse=True)
    return out


def _covered(where: dict, folder_name: str, rules: list[dict], folder_rel: str = "") -> Optional[dict]:
    """已经有条件一样或者覆盖它的规则：标题条件跟它互为子串，并且文件夹条件就是这个订阅文件夹（或它的上一层），
    或者来源名是这个订阅文件夹名的一部分（或者一样）。"""
    t = _fold(where["title_contains"])
    fname = _fold(folder_name)
    for r in rules:
        w = r["where"]
        if w == where:
            return r
        rt = w.get("title_contains")
        if not isinstance(rt, str) or not (_fold(rt) in t or t in _fold(rt)):
            continue
        s, f = w.get("source_contains"), w.get("folder")
        if isinstance(f, str) and folder_rel and (folder_rel == f or folder_rel.startswith(f + "/")):
            return r
        if isinstance(s, str) and _fold(s) in fname:
            return r
    return None


def rule_where(folder_rel: str, prefix: str) -> dict:
    """候选 → 规则条件（已经过 core/tag_organize._where 规范化；写不成抛 OrganizeError）：
    订阅文件夹 + 标题含开头，再限定类型（信息文章）。用 folder 不用 source_contains：名字更长的订阅（simon、simonwillison.net）不会被一起折。"""
    from core import organize_rules, tag_organize
    raw = {"folder": folder_rel, "title_contains": rule_title(prefix)}
    typ = organize_rules.type_of(folder_rel)
    if typ:
        raw["types"] = [typ]
    return tag_organize._where(raw, "fold")


def plan(rows: list[dict], folder_rel: str, rules: list[dict], data: dict, vk: str = "") -> list[dict]:
    """候选 → 要问模型的：[{prefix, where, titles, paths, count, signals, majority}]，最多 ASK_MAX 条。不调模型、不写文件。
    跳过：没有结构信号的、条件写不成规则的、已有规则覆盖的、成员全在别的折叠组里的、这个库的记录里自动建过的 / 建议过的 / 删过的、
    模型说过不是而且成员没多出 REASK_GROWTH 篇的。vk 空时用所有库的记录（series_scan 用）。"""
    from core import organize_rules, tag_organize
    titles = [r["title"] for r in rows]
    folder_name = folder_rel.split("/")[1]
    sel = vk or None
    done = _list(data, "auto", sel) + _list(data, "suggested", sel) + _list(data, "deleted", sel)
    rejected = _list(data, "rejected", sel)
    total = len(rows)
    out = []
    for c in candidates(titles):
        if not c["signals"]:
            continue
        try:
            where = rule_where(folder_rel, c["prefix"])
        except tag_organize.OrganizeError:
            continue
        if _covered(where, folder_name, rules, folder_rel) or any(_same_rec(d, where, folder_rel) for d in done):
            continue
        hits = [r for r in rows if tag_organize._match(r, where, {})]
        count = len(hits)
        if count < MIN_MEMBERS or all(organize_rules.fold_of(r, rules) for r in hits):
            continue
        old = next((x for x in rejected if _same_rec(x, where, folder_rel)), None)
        if old and count < int(old.get("count") or 0) + REASK_GROWTH:
            continue
        out.append({"prefix": c["prefix"], "where": where, "titles": [r["title"] for r in hits],
                    "paths": [r["path"] for r in hits], "count": count, "signals": c["signals"],
                    "majority": count >= total * MAJORITY})
    out.sort(key=lambda p: -p["count"])
    out = out[:ASK_MAX]
    # 长的开头先建：建了以后短的那条（是它的子串）会被当成已覆盖跳过
    out.sort(key=lambda p: -len(p["where"]["title_contains"]))
    return out


def _empty(error: str = "") -> dict:
    return {"created": [], "suggested": [], "asked": 0, "error": error}


def _folder_rel(folder_abs: str, root: str) -> Optional[str]:
    """订阅文件夹相对笔记库 Spark/ 的路径（"/" 分隔，如 信息/mitchellh.com）。
    不在 Spark/ 下（先 realpath，符号链接和 .. 绕出去的也算在外）、或不是 Spark/ 子文件夹下的正好一层：返回 None。"""
    spark = os.path.realpath(os.path.join(root, vault.SPARK_DIRNAME))
    folder = os.path.realpath(folder_abs)
    if not folder.startswith(spark + os.sep):
        return None
    rel = os.path.relpath(folder, spark).replace(os.sep, "/")
    if rel.count("/") != 1:
        return None
    return rel


def run(folder_abs: str, sub_name: str = "", ask: Optional[Ask] = None, *, first: bool = False,
        root: str = "", now: Optional[float] = None, log: Optional[Callable[[str], None]] = None) -> dict:
    """对一个订阅跑一次：{created: [{rule_id, name, count}], suggested: [...], asked: 候选数, error}。
    订阅文件夹不在笔记库的 Spark/ 下：什么都不做。没有要问的候选：不调模型。见文件开头第 3、5 条。"""
    from core import organize_rules, tag_organize
    now = time.time() if now is None else now
    result = _empty()
    root = root or vault.vault_root()
    vk = vault_key(root)
    folder_rel = _folder_rel(folder_abs, root)
    if folder_rel is None:
        return result
    folder_name = folder_rel.split("/")[1]
    sub_name = sub_name or folder_name
    data, ok = _load_store()
    if not ok:
        return _empty("series-fold.json 读不出来，这次不认系列")
    raw_rules = _rules_state(root)
    if raw_rules is None:
        return _empty("折叠规则文件读不出来，这次不认系列")
    reconcile(root, now)
    data = _read()
    rules = organize_rules.load(root)
    if len(rules) >= organize_rules.MAX_RULES:
        return _empty(f"折叠规则已经有 {organize_rules.MAX_RULES} 条，这次不认系列")
    lib = tag_organize._library(root)
    rows = _sub_rows(lib, folder_rel)
    todo = plan(rows, folder_rel, rules, data, vk)
    if not todo:
        return result
    fail = next((x for x in _list(data, "failed", vk) if x.get("folder") == folder_rel), None)
    if fail and len(rows) < int(fail.get("total") or 0) + REASK_GROWTH:
        return result
    result["asked"] = len(todo)
    if ask is None:
        result["error"] = "没配好模型"
        return result
    try:
        answer = ask(build_prompt(sub_name, len(rows), todo), max_tokens=1500, timeout=180)
    except Exception as e:  # noqa: BLE001  模型不可用、出错：这次不建，下次再试
        result["error"] = f"模型没回上来：{e}"
        return result
    try:
        verdict = parse_reply(answer, len(todo))
    except SeriesError as e:   # 回的不对：记一笔，订阅多出几篇再问
        result["error"] = str(e)
        _record("failed", {"vault": vk, "folder": folder_rel, "total": len(rows), "at": now}, by_folder=True)
        return result
    folded: set[str] = set()      # 这一次自动建的规则合起来命中的文章
    total = len(rows)
    for i, p in enumerate(todo, start=1):
        if i not in verdict:
            continue
        name = verdict[i]
        if name is None:
            _record("rejected", {"vault": vk, "where": p["where"], "folder": folder_rel, "count": p["count"], "at": now})
            continue
        rec = {"id": uuid.uuid4().hex[:12], "vault": vk, "name": name, "where": p["where"], "folder": folder_rel,
               "sub_name": sub_name, "count": p["count"], "first": bool(first), "at": now}
        rules = organize_rules.load(root)
        if _covered(p["where"], folder_name, rules, folder_rel):
            continue
        if len(folded | set(p["paths"])) >= total * MAJORITY:   # 这一条自己过半（p["majority"]），或者跟前面建的合起来过半
            _record("suggested", rec)
            result["suggested"].append({"id": rec["id"], "name": name, "count": p["count"]})
            if log:
                log(f"  「{sub_name}」里大部分是「{name}」（{p['count']} 篇），建议折起来")
            continue
        if _rules_state(root) is None:
            result["error"] = "折叠规则文件读不出来，停下"
            break
        try:
            rule = organize_rules.add(name, p["where"], root, now)
        except organize_rules.RulesError:
            continue
        try:
            _record("auto", dict(rec, rule_id=rule["id"], seen=False))
        except SeriesError as e:   # 记录写不进去：刚建的规则删掉，免得以后撤销不了
            organize_rules.remove(rule["id"], root)
            result["error"] = f"记录写不进去，刚建的规则已删掉：{e}"
            break
        folded |= set(p["paths"])
        result["created"].append({"rule_id": rule["id"], "name": name, "count": p["count"]})
        if log:
            log(f"  已把「{sub_name}」的 {p['count']} 篇「{name}」收成一组（可以撤销）")
    return result


def _record(kind: str, rec: dict, by_folder: bool = False) -> None:
    def change(data):
        if by_folder:
            rows = [x for x in _list(data, kind) if not (x.get("vault") == rec["vault"] and x.get("folder") == rec["folder"])]
        else:
            rows = [x for x in _list(data, kind)
                    if not (x.get("vault") == rec["vault"] and _same_rec(x, rec["where"], rec.get("folder") or ""))]
        data[kind] = (rows + [rec])[-KEEP:]
    _update(change)


def ask_from(llm: Optional[dict], stop_flag=None) -> Optional[Ask]:
    """信息批次的模型设置（tracking.run_batch 的 llm）→ ask。没配后端返回 None。
    批次在整批期间占着 Ollama 的闸门（同一个上下文里重入），这里不另外拿闸门。"""
    if not isinstance(llm, dict) or not llm.get("backend"):
        return None
    from core import llm as core_llm

    def ask(prompt, max_tokens=1500, timeout=180):
        return core_llm.complete(prompt, llm["backend"], api_key=llm.get("api_key") or "", model=llm.get("model") or "",
                                 api_base=llm.get("api_base") or "", max_tokens=max_tokens, timeout=timeout,
                                 stop_flag=stop_flag)
    return ask


def paid_where(folder_rel: str) -> dict:
    """付费文章那条规则的条件（已经过 core/tag_organize._where 规范化）：订阅文件夹 + paid: true，再限定类型（信息文章）。"""
    from core import organize_rules, tag_organize
    raw: dict = {"folder": folder_rel, "paid": True}
    typ = organize_rules.type_of(folder_rel)
    if typ:
        raw["types"] = [typ]
    return tag_organize._where(raw, "fold")


def paid_name(sub_name: str) -> str:
    """「<订阅名> 付费文章」，不超过 NAME_MAX 字（订阅名太长就截）。"""
    tail = " 付费文章"
    return (sub_name.strip()[:max(1, NAME_MAX - len(tail))].rstrip() + tail)[:NAME_MAX]


def _paid_covered(where: dict, folder_name: str, rules: list[dict], folder_rel: str) -> Optional[dict]:
    """已经有条件一样、或者把这个订阅的付费文章整个包进去的规则：没有标题条件、没有域名条件，
    文件夹条件是这个订阅（或它的上一层）、或者来源名是订阅文件夹名的一部分，类型没限定或者含信息文章。"""
    fname = _fold(folder_name)
    for r in rules:
        w = r["where"]
        if w == where:
            return r
        if "title_contains" in w or "domains" in w:
            continue
        if "types" in w and where["types"][0] not in w["types"]:
            continue
        f, s = w.get("folder"), w.get("source_contains")
        if isinstance(f, str) and (folder_rel == f or folder_rel.startswith(f + "/")):
            return r
        if isinstance(s, str) and "folder" not in w and _fold(s) in fname:
            return r
    return None


def run_paid(folder_abs: str, sub_name: str = "", *, first: bool = False, root: str = "", now: Optional[float] = None,
             log: Optional[Callable[[str], None]] = None) -> dict:
    """订阅里有了付费文章（文件头 paid: true）：第一次自动建一条折叠规则（不调模型）：
    {"types": ["track"], "folder": "信息/<订阅>", "paid": true}，组名「<订阅名> 付费文章」。
    记进记录文件的 auto（同标题系列，可以撤销；撤销后记成 deleted，以后不再建）。
    不建：订阅文件夹不在 Spark/ 下、没有付费文章、已有覆盖它的规则、成员已经全在别的折叠组里、规则满了、
    记录里自动建过 / 建议过 / 删过。规则文件、记录文件读不出来：不建（检查和记录的做法同 run）。
    返回 {created: [{rule_id, name, count}], error}。"""
    from core import organize_rules, tag_organize
    now = time.time() if now is None else now
    result: dict = {"created": [], "error": ""}
    root = root or vault.vault_root()
    vk = vault_key(root)
    folder_rel = _folder_rel(folder_abs, root)
    if folder_rel is None or organize_rules.type_of(folder_rel) != "track":
        return result
    folder_name = folder_rel.split("/")[1]
    sub_name = sub_name or folder_name
    data, ok = _load_store()
    if not ok:
        result["error"] = "series-fold.json 读不出来，这次不建付费文章的折叠"
        return result
    if _rules_state(root) is None:
        result["error"] = "折叠规则文件读不出来，这次不建付费文章的折叠"
        return result
    reconcile(root, now)
    data = _read()
    rules = organize_rules.load(root)
    if len(rules) >= organize_rules.MAX_RULES:
        return result
    try:
        where = paid_where(folder_rel)
    except tag_organize.OrganizeError:
        return result
    if _paid_covered(where, folder_name, rules, folder_rel):
        return result
    done = _list(data, "auto", vk) + _list(data, "suggested", vk) + _list(data, "deleted", vk)
    if any(_same_rec(d, where, folder_rel) for d in done):
        return result
    rows = _sub_rows(tag_organize._library(root), folder_rel)
    hits = [r for r in rows if tag_organize._match(r, where, {})]
    if not hits or all(organize_rules.fold_of(r, rules) for r in hits):
        return result
    name = paid_name(sub_name)
    try:
        rule = organize_rules.add(name, where, root, now)
    except organize_rules.RulesError:
        return result
    rec = {"id": uuid.uuid4().hex[:12], "vault": vk, "name": name, "where": where, "folder": folder_rel,
           "sub_name": sub_name, "count": len(hits), "first": bool(first), "at": now}
    try:
        _record("auto", dict(rec, rule_id=rule["id"], seen=False))
    except SeriesError as e:   # 记录写不进去：刚建的规则删掉，免得以后撤销不了
        organize_rules.remove(rule["id"], root)
        result["error"] = f"记录写不进去，刚建的规则已删掉：{e}"
        return result
    result["created"].append({"rule_id": rule["id"], "name": name, "count": len(hits)})
    if log:
        log(f"  已把「{sub_name}」的 {len(hits)} 篇付费文章收成一组（可以撤销）")
    return result


def after_batch(sub: dict, new_count: int, llm: Optional[dict], *, stop_flag=None,
                log: Optional[Callable[[str], None]] = None) -> dict:
    """tracking.run_batch 写入了 new_count 篇新文章以后调一次。出了任何错都不抛（折叠只是显示，不能让批次失败）。
    只认配置的笔记库（vault.vault_root()）里的订阅。first：这一批写入的就是这个订阅现在的全部文章（第一次抓取）。"""
    if new_count <= 0 or not isinstance(sub, dict) or not sub.get("folder"):
        return _empty()
    try:
        folder = sub["folder"]
        try:
            total = sum(1 for f in os.listdir(folder) if f.endswith(".md") and not f.startswith("."))
        except OSError:
            total = 0
        first = total > 0 and new_count >= total - 1   # 订阅文件夹里还有一份总览页（<订阅>.md）
        import logging
        try:   # 认标题系列和付费文章那一组互不相干：各自接住，一个出错不拦另一个
            result = run(folder, sub.get("name") or "", ask_from(llm, stop_flag), first=first, log=log)
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).exception("认系列出错，这次不折叠")
            result = _empty(str(e))
        try:
            paid = run_paid(folder, sub.get("name") or "", first=first, log=log)
            result["created"] = list(result["created"]) + paid["created"]
            result["error"] = result["error"] or paid["error"]
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("付费文章折叠出错，这次不折叠")
        return result
    except Exception as e:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("认系列出错，这次不折叠")
        return _empty(str(e))


# ---------------------------------------------------------------- 提示和用户操作

def notices(root: str = "", now: Optional[float] = None) -> list[dict]:
    """给 Mac 列表顶上那一行（只有当前库的）：[{id, kind: created|suggested, folder, sub_name, name, count, rule_id, first, text, action}]，新的在前。"""
    root = root or vault.vault_root()
    vk = vault_key(root)
    reconcile(root, now)
    data = _read()
    out = []
    for a in _list(data, "auto", vk):
        if a.get("seen"):
            continue
        head = f"新订阅 {a.get('sub_name')}" if a.get("first") else f"订阅 {a.get('sub_name')}"
        out.append({"id": a.get("id"), "kind": "created", "folder": a.get("folder") or "", "sub_name": a.get("sub_name") or "",
                    "name": a.get("name") or "", "count": a.get("count") or 0, "rule_id": a.get("rule_id") or "",
                    "first": bool(a.get("first")), "at": a.get("at") or 0,
                    "text": f"{head}：已把 {a.get('count')} 篇「{a.get('name')}」收成一组", "action": "撤销"})
    for s in _list(data, "suggested", vk):
        out.append({"id": s.get("id"), "kind": "suggested", "folder": s.get("folder") or "", "sub_name": s.get("sub_name") or "",
                    "name": s.get("name") or "", "count": s.get("count") or 0, "rule_id": "",
                    "first": bool(s.get("first")), "at": s.get("at") or 0,
                    "text": f"{s.get('sub_name')} 里大部分是「{s.get('name')}」，要折起来吗", "action": "折叠"})
    out.sort(key=lambda n: -float(n["at"] or 0))
    return out


def _find(data: dict, kind: str, nid: str, vk: str) -> Optional[dict]:
    return next((x for x in _list(data, kind, vk) if x.get("id") == nid), None)


def undo(nid: str, root: str = "", now: Optional[float] = None) -> dict:
    """撤销当前库里一条自动建的：删掉规则，记成删过（同样的条件以后不再自动建）。
    没有这条抛 SeriesError。规则文件读不出来抛 SeriesError（不改记录）。规则已经不在了：照样记成删过。"""
    from core import organize_rules
    now = time.time() if now is None else now
    root = root or vault.vault_root()
    vk = vault_key(root)
    rec = _find(_read(), "auto", nid, vk)
    if rec is None:
        raise SeriesError("没有这条自动折叠（可能已经撤销了）")
    rule_id = rec.get("rule_id") or ""
    if organize_rules.remove(rule_id, root) is None:
        current = _rules_state(root)
        if current is None:
            raise SeriesError("折叠规则文件读不出来，没有撤销")
        if any(isinstance(r, dict) and r.get("id") == rule_id for r in current):
            raise SeriesError("规则没删掉，再试一次")
        # 规则已经不在了（在别处删掉的）：按删过记

    def change(data):
        data["auto"] = [x for x in _list(data, "auto") if x.get("id") != nid]
        data["deleted"] = (_list(data, "deleted") + [{"vault": vk, "where": rec["where"], "folder": rec.get("folder") or "",
                                                      "at": now}])[-KEEP:]
    _update(change)
    return rec


def accept(nid: str, root: str = "", now: Optional[float] = None) -> dict:
    """采纳当前库里一条建议：建规则（走 organize_rules.add），记成自动建过、已看过。返回规则。
    没有这条、规则文件读不出来、规则建不成：抛 SeriesError。记录写不进去：删掉刚建的规则，抛 SeriesError。"""
    from core import organize_rules
    now = time.time() if now is None else now
    root = root or vault.vault_root()
    vk = vault_key(root)
    rec = _find(_read(), "suggested", nid, vk)
    if rec is None:
        raise SeriesError("没有这条建议（可能已经处理了）")
    if _rules_state(root) is None:
        raise SeriesError("折叠规则文件读不出来，没有折叠")
    try:
        rule = organize_rules.add(rec["name"], rec["where"], root, now)
    except organize_rules.RulesError as e:
        raise SeriesError(str(e)) from e

    def change(data):
        data["suggested"] = [x for x in _list(data, "suggested") if x.get("id") != nid]
        data["auto"] = (_list(data, "auto") + [dict(rec, rule_id=rule["id"], seen=True, at=now)])[-KEEP:]
    try:
        _update(change)
    except SeriesError:
        organize_rules.remove(rule["id"], root)
        raise
    return rule


def dismiss(nid: str, now: Optional[float] = None) -> None:
    """关掉提示：自动建的记成看过（规则留着）；建议记成拒绝过（以后不再建议）。没有这条不报错。"""
    now = time.time() if now is None else now

    def change(data):
        auto = _list(data, "auto")
        for a in auto:
            if a.get("id") == nid:
                a["seen"] = True
        data["auto"] = auto
        sug = _list(data, "suggested")
        gone = [s for s in sug if s.get("id") == nid]
        if gone:
            data["suggested"] = [s for s in sug if s.get("id") != nid]
            data["deleted"] = (_list(data, "deleted") + [{"vault": g.get("vault") or "", "where": g["where"],
                                                          "folder": g.get("folder") or "", "at": now} for g in gone])[-KEEP:]
    _update(change)
