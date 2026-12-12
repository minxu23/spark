"""和智能体一起整理标签（复盘页「主题」）：模型只把用户的话翻成指令，程序在本地筛、预览，用户点了才写，写了能撤销。

一轮对话：用户说一句 → 模型回一个 JSON {reply, plans}（plans 0–8 条指令）→ 每条指令校验，过了的由程序按条件
在本地筛出条目做成预览卡片，不过的那条显示原因、其余照常。模型看到的只有：对话（有轮数和字数上限）、动作和条件的说明、
已有标签表（上限 tags.VOCAB_MAX）、来源名 / 域名 / 文件夹及各自篇数（各有上限）、前面几条指令按现在重新筛的摘要
（只带标题和来源）。模型不读正文，不改文件。对话存在设置目录（core/tag_chats.py）。

指令（validate_plan 校验，字段不认识、条件为空（add_tag、remove_tag 会命中全库）、标签名不合格都拒绝）：
- add_tag {tag, where}：加标签（先过别名；已有的不算改动）。
- remove_tag {tag, where}：去标签。来自来源文件夹规则、处理记录 categories 的去不掉，预览里说明并跳过。
- merge {src: [..], dst}：几个已有标签并到 dst（可以是新标签），逐个调 tags.set_alias，中途失败把已设的撤回。
- query {where}：只列出来，不写。
where（全部是「且」）：types、domains（含子域）、source_contains、folder（相对 Spark/）、has_tag、lacks_tag、
title_contains、date_from、date_to。

标签写到哪（沿用 core/tags 的规则）：
- 剪藏、论文：文件头的 tags 行（只改这一行，没有就在文件头末尾加一行，其余字节不动）。跟数据清理合并图片
  （core/cleanup._merge）同一套：拿着 clips.DOC_LOCK，先把改写记进 Spark/剪藏/.renames.json 的 rewritten
  （clips.update_journal + migrate_times.merge_rewritten：手机拿改之前那版做 base 交来的修改照收，
  sync_apply.same_version → clips.migrated_from），再逐篇比内容、原子写并保留修改时间（migrate_times._write_keep_times），
  最后重写剪藏式文件夹的索引.md（索引按标签归组；信息文章文件夹没有索引，不生成）。
- 文件头里写了标签的信息文章（剪藏写法，tags 不是空的）：标签以文件为准（tags._group_item），跟剪藏走同一个函数、
  同一套锁和记账。rewritten 记在 Spark/剪藏/.renames.json：clips._journal_folder 对信息文章给的就是这份，
  跟 tools/migrate_feed_articles.py 一样。
- 播客、演讲、文件头没有标签的信息文章：Spark/.tags.json 的 docs（tags._user_update），不改原文件，不给它们加 tags 行。
- 每次改写文件头（撤销也算）另记一份标签改写账（设置目录的 tag-rewrites.json：按路径分组，每条是改前指纹、改后指纹、增减，
  每篇留最近 20 条）。手机拿改前那版交来、被判成同一版照写时，core/remote_tasks 调 carry_tag_rewrites
  把这几次增减接到手机那份的 tags 行上，免得标签改动被冲掉（.renames.json 的格式手机要读，不往里加）。

执行（apply）按存下的指令重新筛，只认前端勾的路径里仍然命中、仍然要改的；每次写都进操作记录（设置目录的
tag-organize-log.json，留最近 20 次），撤销对记录里实际改过的路径做反向动作。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime
from typing import Optional
from urllib.parse import urlsplit

from core import clips, layout, tag_chats, tags, vault

Ask = tags.Ask


class OrganizeError(ValueError):
    pass


class _Skip(Exception):
    pass


ACTIONS = ("add_tag", "remove_tag", "merge", "query", "fold", "delete_rule")
RULE_ACTIONS = ("fold", "delete_rule")   # 存、删长期规则（core/organize_rules），不改文章
TYPES = ("clip", "paper", "episode", "talk", "track")
TYPE_TEXT = {"clip": "剪藏", "paper": "论文", "episode": "播客", "talk": "演讲", "track": "信息文章"}
PLAN_KEYS = ("action", "tag", "where", "src", "dst", "suggest", "name", "rule")
WHERE_KEYS = ("types", "domains", "source_contains", "folder", "has_tag", "lacks_tag",
              "title_contains", "date_from", "date_to", "paid")
MAX_PLANS = 8           # 一轮最多采用几条指令
MERGE_SRC_MAX = 20
SUGGEST_MAX = 5         # 相近标签最多显示几个
MODEL_SUGGEST_MAX = 3
TEXT_MAX = 200          # 条件里一段文字最长
LIST_MAX = 120          # 来源名、域名、文件夹各附给模型多少个
SIMILAR_PAIRS_MAX = 30  # 附给模型的写法相近的标签最多几对
QUERY_MAX = 300         # query 预览最多列几条（只看）
EXAMPLES = 5            # 摘要里带几条标题
MESSAGE_CHARS = 2000    # 用户一条最长
REPLY_CHARS = 1000      # 智能体回复最长
HISTORY_MESSAGES = 20   # 带给模型的对话最多几条
HISTORY_CHARS = 8000    # 带给模型的对话最多多少字（超出截掉最早的）
CONTEXT_PLANS = 16      # 带给模型的前面几条指令
PATHS_MAX = 20000
LOG_NAME = "tag-organize-log.json"
LOG_KEEP = 20

SOURCE_RULE_REASON = "这个标签来自来源文件夹规则，这里去不掉（要去掉就改来源文件夹规则）"
CATEGORY_REASON = "这个标签来自网站列表页的分类（处理记录里的 categories），这里去不掉"


# ---------------------------------------------------------------- 校验指令

_DOMAIN_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _bad_text(v) -> bool:
    return not isinstance(v, str) or not v.strip() or len(v.strip()) > TEXT_MAX or any(ord(c) < 32 or ord(c) == 127 for c in v)


def _text(v, field: str) -> str:
    if _bad_text(v):
        raise OrganizeError(f"条件 {field} 要是一段不超过 {TEXT_MAX} 字的文字")
    return v.strip()


def _tag_arg(v, field: str) -> str:
    if v is None or v == "":
        raise OrganizeError(f"要给 {field}")
    if not isinstance(v, str) or not tags._name_ok(v.strip()):
        raise OrganizeError(f"「{v}」不能当标签：标签不超过 {tags.TAG_MAX_CHARS} 个字，不能带竖线、换行，"
                            f"也不能是「AI」「人工智能」「科技」「技术」这类泛词")
    return v.strip()


def _where(raw, action: str) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise OrganizeError("where 要是一个对象")
    unknown = [str(k) for k in raw if k not in WHERE_KEYS]
    if unknown:
        raise OrganizeError(f"不认识的条件：{'、'.join(unknown)}")
    out: dict = {}
    for k, v in raw.items():
        if k == "types":
            if not isinstance(v, list) or not v or any(t not in TYPES for t in v):
                raise OrganizeError(f"types 要从 {'、'.join(TYPES)} 里选，不能是空的")
            out[k] = sorted(set(v), key=TYPES.index)
        elif k == "domains":
            if not isinstance(v, list) or not v:
                raise OrganizeError("domains 要是不空的域名列表")
            ds: list[str] = []
            for d in v:
                d2 = d.strip().lower().rstrip(".") if isinstance(d, str) else ""
                if d2.startswith("*."):
                    d2 = d2[2:]
                d2 = d2.lstrip(".")
                if len(d2) > 253 or not _DOMAIN_RE.fullmatch(d2):
                    raise OrganizeError(f"域名写法不对：{d}")
                if d2 not in ds:
                    ds.append(d2)
            out[k] = ds
        elif k in ("source_contains", "title_contains"):
            out[k] = _text(v, k)
        elif k == "folder":
            f = _text(v, k).strip("/")
            if f.startswith(vault.SPARK_DIRNAME + "/"):
                f = f[len(vault.SPARK_DIRNAME) + 1:]
            parts = f.split("/")
            if any(p in ("", ".", "..") for p in parts) or "\\" in f:
                raise OrganizeError(f"文件夹写法不对：{v}")
            out[k] = "/".join(parts)
        elif k in ("has_tag", "lacks_tag"):
            out[k] = _tag_arg(v, k)
        elif k == "paid":
            if v is not True:
                raise OrganizeError("paid 只能是 true")
            out[k] = True
        else:
            s = v.strip() if isinstance(v, str) else ""
            try:
                if not _DATE_RE.fullmatch(s):
                    raise ValueError
                date.fromisoformat(s)
            except ValueError:
                raise OrganizeError(f"{k} 要写成 YYYY-MM-DD：{v}") from None
            out[k] = s
    if out.get("date_from") and out.get("date_to") and out["date_from"] > out["date_to"]:
        raise OrganizeError("date_from 比 date_to 晚")
    if not out and action != "query":
        raise OrganizeError("没有筛选条件：会命中整个笔记库，没有采用")
    return out


def _legacy_validate_plan(raw) -> dict:
    """模型给的一条指令 → 规范化的指令；不合格抛 OrganizeError（带原因）。"""
    if not isinstance(raw, dict):
        raise OrganizeError("指令要是一个 JSON 对象")
    unknown = [str(k) for k in raw if k not in PLAN_KEYS]
    if unknown:
        raise OrganizeError(f"不认识的字段：{'、'.join(unknown)}")
    action = raw.get("action")
    if action not in ACTIONS:
        raise OrganizeError(f"不认识的动作：{action}")
    sug = raw.get("suggest", [])
    if not isinstance(sug, list):
        raise OrganizeError("suggest 要是标签列表")
    sug = list(dict.fromkeys(s.strip() for s in sug if isinstance(s, str) and tags._name_ok(s.strip())))[:MODEL_SUGGEST_MAX]
    if action in RULE_ACTIONS:
        return _validate_rule_plan(raw, action)
    for k in ("name", "rule"):
        if k in raw:
            raise OrganizeError(f"{action} 不带 {k}")
    if action == "merge":
        for k in ("tag", "where"):
            if raw.get(k) not in (None, "", {}):
                raise OrganizeError(f"merge 不带 {k}")
        src = raw.get("src")
        if isinstance(src, str):
            src = [src]
        if not isinstance(src, list) or not src:
            raise OrganizeError("merge 要给 src（一个或几个已有标签）")
        if len(src) > MERGE_SRC_MAX:
            raise OrganizeError(f"一次最多并 {MERGE_SRC_MAX} 个标签")
        dst = _tag_arg(raw.get("dst"), "dst")
        srcs: list[str] = []
        for s in src:
            s = _tag_arg(s, "src")
            if s != dst and s not in srcs:
                srcs.append(s)
        if not srcs:
            raise OrganizeError("src 里只有 dst 自己")
        return {"action": "merge", "src": srcs, "dst": dst, "suggest": sug}
    for k in ("src", "dst"):
        if k in raw:
            raise OrganizeError(f"{action} 不带 {k}")
    out = {"action": action, "where": _where(raw.get("where"), action)}
    if action == "query":
        if raw.get("tag") not in (None, ""):
            raise OrganizeError("query 不带 tag")
        return out
    out["tag"] = _tag_arg(raw.get("tag"), "tag")
    out["suggest"] = sug
    return out


def _validate_rule_plan(raw: dict, action: str) -> dict:
    """fold：{name, where}，条件只能用列表行上就有的几种（organize_rules.RULE_WHERE_KEYS）；delete_rule：{rule: 规则 id}。"""
    from core import organize_rules
    allowed = {"fold": ("action", "name", "where"), "delete_rule": ("action", "rule")}[action]
    extra = [k for k in raw if k not in allowed and raw.get(k) not in (None, "", [], {})]
    if extra:
        raise OrganizeError(f"{action} 不带 {'、'.join(extra)}")
    if action == "delete_rule":
        rid = raw.get("rule")
        if not isinstance(rid, str) or not organize_rules.RULE_ID_RE.fullmatch(rid):
            raise OrganizeError("delete_rule 要给 rule（规则 id，12 位十六进制）")
        return {"action": action, "rule": rid}
    try:
        name = organize_rules.check_name(raw.get("name"))
        where = organize_rules.check_where(_where(raw.get("where"), action))
    except organize_rules.RulesError as e:
        raise OrganizeError(str(e)) from None
    return {"action": action, "name": name, "where": where}


_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n(.*)\n[ \t]*```", re.S)


def parse_reply(text: str) -> tuple[str, list, int]:
    """模型的回复 → (reply, plans 原样, 超出上限没采用的条数)。整个回复必须就是一个 JSON 对象（可以包在一个代码块里），
    前后多了别的文字、解析不出来、plans 不是列表、reply 和 plans 都没有：抛 OrganizeError。约定以外的字段不采用。"""
    s = str(text or "").strip()
    m = _FENCE_RE.fullmatch(s)
    if m:
        s = m.group(1).strip()
    if not (s.startswith("{") and s.endswith("}")):
        raise OrganizeError("模型回的不只是一个 JSON 对象，没有采用")
    try:
        obj = json.loads(s)
    except ValueError:
        raise OrganizeError("模型回的 JSON 解析不出来，没有采用") from None
    if not isinstance(obj, dict):
        raise OrganizeError("模型回的不是 JSON 对象，没有采用")
    reply = obj.get("reply")
    reply = reply.strip()[:REPLY_CHARS] if isinstance(reply, str) else ""
    plans = obj.get("plans", [])
    if plans is None:
        plans = []
    if not isinstance(plans, list):
        raise OrganizeError("模型回的 plans 不是列表，没有采用")
    if not reply and not plans:
        raise OrganizeError("模型没给回复，也没给指令")
    return reply, plans[:MAX_PLANS], max(0, len(plans) - MAX_PLANS)


# ---------------------------------------------------------------- 汇总条目

def _host(url) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        h = urlsplit(url.strip()).hostname or ""
    except ValueError:
        return ""
    return h.lower().rstrip(".")


def _front_url(root: str, rel: str) -> str:
    try:
        with open(os.path.join(root, *rel.split("/")), encoding="utf-8", errors="replace") as f:
            url = clips.frontmatter(f.read(8192)).get("url")
    except OSError:
        return ""
    return url if isinstance(url, str) else ""


def _is_paid(root: str, folder: str, main: str, cache: dict) -> bool:
    """信息文章的文件头写着 paid: true（付费文章，只有前半篇）。按订阅文件夹读一遍（core/clips.load_clips 有缓存）。"""
    if folder not in cache:
        try:
            cache[folder] = {unicodedata.normalize("NFC", c["name"]) for c in clips.load_clips(root, folder) if c.get("paid")}
        except OSError:
            cache[folder] = set()
    return unicodedata.normalize("NFC", os.path.basename(main)) in cache[folder]


def _entries(root: str, index: dict) -> list[dict]:
    """全部条目，带筛选和写标签要用的字段：path（相对 Spark/）、title、date、type、source、url、host、folder（相对 Spark/）、
    tags（显示的正式标签）、store（front：文件头的 tags 行，剪藏、论文、文件头有标签的信息文章；docs：.tags.json）、
    own（自己记的那部分）、src_tags（来源文件夹规则给的）、cats（处理记录 categories 给的）、paths（一期的全部文件）。
    标签的算法同 core/tags（_frontmatter_items、_group_item）。"""
    a = index["aliases"]
    sp = vault.SPARK_DIRNAME + "/"
    out: list[dict] = []
    paid_cache: dict[str, set] = {}
    for rel_dir, typ in ((clips.CLIPS_DIR, "clip"), (clips.PAPERS_DIR, "paper")):
        for c in clips.load_clips(root, rel_dir):
            shown = tags._clean_tags(c["tags"], a)
            out.append({"path": f"{rel_dir}/{c['name']}"[len(sp):], "title": c["title"],
                        "date": c["clipped"] or c["published"], "type": typ, "source": c["source"],
                        "url": c["url"], "host": _host(c["url"]), "folder": rel_dir[len(sp):],
                        "tags": shown, "store": "front", "own": shown, "src_tags": [], "cats": []})
    for g in tags._episode_groups(root):
        it = tags._group_item(root, g, index)
        main = tags.main_file(g["files"])
        paths = [f[len(sp):] for f in g["files"]]
        row = g["row"]
        entry = row.get("entry") if isinstance(row.get("entry"), dict) else {}
        url = entry.get("url") if isinstance(entry.get("url"), str) else ""
        feed = clips.is_feed_article(main)
        if feed and not url:
            url = _front_url(root, main)
        fm_tags = tags._front_tags(root, main) if feed else None
        src_tags = tags._clean_tags(tags.source_tags(tags.folder_of(paths), index.get("sources") or {}), a)
        if fm_tags:
            # 文件头写了标签的信息文章：标签以文件为准（tags._group_item），跟剪藏一样改文件头的 tags 行。
            # 「tags: []」（空）的不算：读的时候照旧查 .tags.json，所以也照旧记在 .tags.json
            store, own = "front", tags._clean_tags(fm_tags, a)
        else:
            m = tags.main_file(paths)
            hit = next((k for k in [m] + sorted(p for p in paths if p != m) if k in index["docs"]), None)
            store, own = "docs", tags._clean_tags(index["docs"][hit] if hit else [], a)
        out.append({"path": it["path"], "title": it["title"], "date": it["date"], "type": it["type"],
                    "source": it["source"], "url": url, "host": _host(url), "folder": g["folder"][len(sp):],
                    "paid": feed and _is_paid(root, g["folder"], main, paid_cache),
                    "tags": it["tags"], "store": store, "own": own, "src_tags": src_tags,
                    "cats": list(it.get("_cats") or []), "paths": paths})
    # 保险箱（Spark/保险箱/）不当条目：标签整理、折叠、折叠综述（core/fold_digest.members）都从这里取
    return [e for e in out if not layout.is_vault_rel(e["path"])]


def _library(root: str = "") -> dict:
    root = root or vault.vault_root()
    index = tags.load(root)
    entries = _entries(root, index)
    counts: dict[str, int] = {}
    for e in entries:
        for t in set(e["tags"]):
            counts[t] = counts.get(t, 0) + 1
    return {"root": root, "index": index, "entries": entries, "counts": counts}


# ---------------------------------------------------------------- 筛选

def _fold(s: str) -> str:
    return unicodedata.normalize("NFKC", s).casefold()


def _match(e: dict, where: dict, aliases: dict) -> bool:
    if "types" in where and e["type"] not in where["types"]:
        return False
    if "domains" in where:
        h = e["host"]
        if not h or not any(h == d or h.endswith("." + d) for d in where["domains"]):
            return False
    if "source_contains" in where and _fold(where["source_contains"]) not in _fold(e["source"] or ""):
        return False
    if "folder" in where and not e["path"].startswith(where["folder"] + "/"):
        return False
    if "has_tag" in where and tags.resolve(where["has_tag"], aliases) not in e["tags"]:
        return False
    if "lacks_tag" in where and tags.resolve(where["lacks_tag"], aliases) in e["tags"]:
        return False
    if "title_contains" in where and _fold(where["title_contains"]) not in _fold(e["title"] or ""):
        return False
    if "paid" in where and not e.get("paid"):
        return False
    day = (e["date"] or "")[:10]
    if "date_from" in where and not (day and day >= where["date_from"]):
        return False
    if "date_to" in where and not (day and day <= where["date_to"]):
        return False
    return True


def _hits(lib: dict, where: dict) -> list[dict]:
    a = lib["index"]["aliases"]
    hits = sorted((e for e in lib["entries"] if _match(e, where, a)), key=lambda e: e["path"])
    hits.sort(key=lambda e: e["date"] or "", reverse=True)
    return hits


def _pub(e: dict) -> dict:
    return {"path": e["path"], "title": e["title"], "source": e["source"], "date": e["date"], "type": e["type"]}


def describe_where(where: dict) -> str:
    parts = []
    if "types" in where:
        parts.append("类型：" + "、".join(TYPE_TEXT[t] for t in where["types"]))
    if "domains" in where:
        parts.append("域名：" + "、".join(where["domains"]))
    if "source_contains" in where:
        parts.append(f"来源名含「{where['source_contains']}」")
    if "folder" in where:
        parts.append(f"文件夹：{where['folder']}")
    if "has_tag" in where:
        parts.append(f"有标签「{where['has_tag']}」")
    if "lacks_tag" in where:
        parts.append(f"没有标签「{where['lacks_tag']}」")
    if "title_contains" in where:
        parts.append(f"标题含「{where['title_contains']}」")
    if "paid" in where:
        parts.append("付费文章（只有前半篇）")
    if "date_from" in where or "date_to" in where:
        parts.append(f"日期：{where.get('date_from', '')} 到 {where.get('date_to', '')}".replace("： 到", "：到").rstrip())
    return "；".join(parts) or "全部"


def _and(words: list) -> str:
    """「a」「a和b」「a、b和c」"""
    return words[0] if len(words) == 1 else "、".join(words[:-1]) + "和" + words[-1]


def plain_where(where: dict, matched: int) -> str:
    """条件和命中篇数写成一句话，给卡片用（describe_where 是工程写法，留给悬停提示）。
    例：来源名里有「a16z」、标题里有「Investing in」的 16 篇信息文章。手机 OrganizeRules.swift 照抄，
    用例在 tests/fixtures/organize_plain_cases.json。"""
    parts = []
    if "domains" in where:
        parts.append("来自 " + " 或 ".join(where["domains"]))
    if "source_contains" in where:
        parts.append(f"来源名里有「{where['source_contains']}」")
    if "folder" in where:
        parts.append(f"在「{where['folder']}」文件夹里")
    if "title_contains" in where:
        parts.append(f"标题里有「{where['title_contains']}」")
    if "has_tag" in where:
        parts.append(f"带标签「{where['has_tag']}」")
    if "lacks_tag" in where:
        parts.append(f"没有标签「{where['lacks_tag']}」")
    if "paid" in where:
        parts.append("是付费文章（只有前半篇）")
    d_from, d_to = where.get("date_from"), where.get("date_to")
    if d_from and d_to:
        parts.append(f"{d_from} 到 {d_to} 之间")
    elif d_from:
        parts.append(f"{d_from} 以后")
    elif d_to:
        parts.append(f"{d_to} 以前")
    noun = _and([TYPE_TEXT[t] for t in where["types"]]) if where.get("types") else "文章"
    if not parts:
        return f"全部 {matched} 篇{noun}"
    head = "、".join(parts)
    gap = " " if head[-1].isascii() and head[-1].isalnum() else ""   # 英文、数字和中文之间空一格
    return f"{head}{gap}的 {matched} 篇{noun}"


# ---------------------------------------------------------------- 相近标签

def _squash(s: str) -> str:
    return re.sub(r"[\s\-_‐‑‒–—―]+", "", _fold(s))


def _lev(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _close(a: str, b: str, contain: bool = True) -> bool:
    """两个标签（已经 _squash 过）算不算相近：相等；互为包含（短的那个至少 3 个字符，或者至少 2 个且两边都有非 ASCII 字符）；
    编辑距离：短的至少 4 个字符时差 1 个，至少 8 个字符时差 2 个以内。"""
    if not a or not b:
        return False
    if a == b:
        return True
    short = min(len(a), len(b))
    if contain and (a in b or b in a):
        if short >= 3 or (short >= 2 and not a.isascii() and not b.isascii()):
            return True
    return short >= 4 and _lev(a, b) <= (2 if short >= 8 else 1)


def similar_tags(tag: str, lib: dict, model: list[str] = ()) -> list[dict]:
    """tag 是新标签时，库里相近的已有正式标签：[{tag, count}]。正式标签和别名写法都查（别名命中时给它指向的正式标签）。
    model：模型在 suggest 里附带的（只认库里有的）。本地找到的在前，合并去重，最多 SUGGEST_MAX 个。"""
    a, counts = lib["index"]["aliases"], lib["counts"]
    me = tags.resolve(tag, a)
    t = _squash(tag)
    local: dict[str, int] = {}
    for name in list(counts) + list(a):
        canon = tags.resolve(name, a)
        if canon == me or canon not in counts or canon in local:
            continue
        if _close(t, _squash(name)):
            local[canon] = counts[canon]
    out = sorted(local.items(), key=lambda kv: (-kv[1], kv[0]))
    for s in model:
        canon = tags.resolve(s, a)
        if canon != me and canon in counts and canon not in local:
            local[canon] = counts[canon]
            out.append((canon, counts[canon]))
    return [{"tag": k, "count": n} for k, n in out[:SUGGEST_MAX]]


def _similar_pairs(vocab: list[str]) -> list[tuple[str, str]]:
    """附给模型的：已有标签里写法相近的几对（只按相等和编辑距离，不按包含，免得「数据」「数据工程」这类一大片）。"""
    sq = [(v, _squash(v)) for v in vocab]
    out = []
    for i, (x, sx) in enumerate(sq):
        for y, sy in sq[i + 1:]:
            if _close(sx, sy, contain=False):
                out.append((x, y))
                if len(out) >= SIMILAR_PAIRS_MAX:
                    return out
    return out


# ---------------------------------------------------------------- 文件头的 tags 行

_TAGS_LINE_RE = re.compile(r"tags:")


def _split_header(text: str) -> tuple[list[str], Optional[int], int]:
    """(文件头的各行, tags 行在第几行（没有是 None）, 结尾「\\n---\\n」的位置)。认不出来抛 _Skip（带原因）。"""
    if not text.startswith("---\n"):
        raise _Skip("没有文件头")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise _Skip("文件头没有结尾")
    lines = text[4:end].split("\n")
    # 跟 clips.frontmatter 一样认：有冒号、冒号前去掉空白是 tags 的行。认出来但写法不规矩的（行首有空白、
    # 冒号前有空白）宁可跳过，不另加一行
    idxs = [i for i, ln in enumerate(lines) if ":" in ln and ln.split(":", 1)[0].strip() == "tags"]
    if len(idxs) > 1:
        raise _Skip("文件头里有不止一行 tags")
    idx = idxs[0] if idxs else None
    if idx is not None and not _TAGS_LINE_RE.match(lines[idx]):
        raise _Skip("tags 行的写法不规矩（行首或冒号前有空白），这一版不改")
    if idx is not None and not lines[idx].split(":", 1)[1].strip() \
            and idx + 1 < len(lines) and re.match(r"\s*-\s", lines[idx + 1]):
        raise _Skip("tags 写成了多行列表，这一版不改")
    return lines, idx, end


def _tag_values(line: str) -> list[str]:
    v = line.split(":", 1)[1].strip()
    if v.startswith('"'):
        try:
            v = json.loads(v)
        except ValueError:
            pass
    return clips._tags(v) if v else []


def _tags_line(values: list[str]) -> str:
    return "tags: " + json.dumps(values, ensure_ascii=False)


def _put_tags_line(lines: list[str], idx: Optional[int], values: list[str]) -> str:
    """把 tags 行写成 values：原来有就换掉那一行，没有就加在文件头末尾。返回写进去的那一行。"""
    line = _tags_line(values)
    if idx is None:
        lines.append(line)
    else:
        lines[idx] = line
    return line


def _join(lines: list[str], text: str, end: int) -> str:
    return "---\n" + "\n".join(lines) + text[end:]


def _rewrite_front(text: str, action: str, tag: str, aliases: dict) -> Optional[tuple[str, Optional[str], str, list]]:
    """改文件头的 tags 行：(新全文, 原来那行（没有是 None）, 新那行, 去掉的原写法)；不用改返回 None；认不出抛 _Skip。"""
    lines, idx, end = _split_header(text)
    raw = _tag_values(lines[idx]) if idx is not None else []
    removed: list[str] = []
    if action == "add_tag":
        if any(tags.resolve(t, aliases) == tag for t in raw):
            return None
        values = raw + [tag]
    else:
        removed = [t for t in raw if tags.resolve(t, aliases) == tag]
        if not removed:
            return None
        values = [t for t in raw if tags.resolve(t, aliases) != tag]
    orig = lines[idx] if idx is not None else None
    new_line = _put_tags_line(lines, idx, values)
    return _join(lines, text, end), orig, new_line, removed


def _unrewrite_front(text: str, rec: dict, action: str, tag: str) -> Optional[str]:
    """撤销一篇的文件头改动。tags 行还是当时写的那行：换回原来那行（原来没有就去掉这行），逐字节回到原样；
    后来又被改过：只做反向动作（加的那个去掉 / 去掉的加回来）。不用改返回 None。"""
    lines, idx, end = _split_header(text)
    cur = lines[idx] if idx is not None else None
    if cur is not None and cur == rec["new_line"]:
        if rec.get("orig_line") is None:
            del lines[idx]
        else:
            lines[idx] = rec["orig_line"]
        return _join(lines, text, end)
    if cur is None:
        return None
    raw = _tag_values(cur)
    if action == "add_tag":
        if tag not in raw:
            return None
        i = len(raw) - 1 - raw[::-1].index(tag)
        raw = raw[:i] + raw[i + 1:]
    else:
        back = [t for t in rec.get("removed") or [] if t not in raw]
        if not back:
            return None
        raw = raw + back
    lines[idx] = _tags_line(raw)
    return _join(lines, text, end)


def _safe_full(root: str, vrel: str) -> Optional[str]:
    full = os.path.join(root, *vrel.split("/"))
    real_root = os.path.realpath(root)
    if os.path.islink(full) or not os.path.realpath(full).startswith(real_root + os.sep) or not os.path.isfile(full):
        return None
    return full


def _read_text(full: str) -> str:
    with open(full, "rb") as f:
        return f.read().decode("utf-8")


# ---------------------------------------------------------------- 预览

def _classify(e: dict, action: str, tag: str, aliases: dict, root: str) -> tuple[str, str]:
    """一条命中的条目：("change"|"same"|"skip"|"", 原因)。""：跟这条指令无关（去标签时它本来就没有）。"""
    if action == "add_tag":
        if tag in e["tags"]:
            return "same", ""
    elif tag not in e["tags"]:
        return "", ""
    if action == "remove_tag":
        if tag in e["src_tags"]:
            return "skip", SOURCE_RULE_REASON
        if tag in e["cats"]:
            return "skip", CATEGORY_REASON
        if tag not in e["own"]:
            return "skip", "找不到这个标签记在哪里"
    if e["store"] == "front":
        full = _safe_full(root, f"{vault.SPARK_DIRNAME}/{e['path']}")
        if not full:
            return "skip", "路径不在笔记库里，或者是符号链接"
        try:
            if _rewrite_front(_read_text(full), action, tag, aliases) is None:
                return "same", ""
        except _Skip as why:
            return "skip", str(why)
        except (OSError, UnicodeDecodeError):
            return "skip", "读不出来（或者不是 UTF-8）"
    return "change", ""


def _legacy_preview(instr: dict, lib: dict) -> dict:
    """按指令在本地筛，返回预览（不写）。merge 的 src 不在库里、已经并过了：抛 OrganizeError。"""
    if instr["action"] == "merge":
        return _preview_merge(instr, lib)
    if instr["action"] in RULE_ACTIONS:
        return _preview_rule(instr, lib)
    a = lib["index"]["aliases"]
    hits = _hits(lib, instr["where"])
    base = {"ok": True, "action": instr["action"], "instruction": instr, "conditions": describe_where(instr["where"]),
            "plain": plain_where(instr["where"], len(hits)), "matched": len(hits), "examples": [{"title": e["title"], "source": e["source"]} for e in hits[:EXAMPLES]]}
    if instr["action"] == "query":
        base["items"] = [_pub(e) for e in hits[:QUERY_MAX]]
        return base
    tag = tags.resolve(instr["tag"], a)
    items, skipped, same = [], [], 0
    for e in hits:
        kind, why = _classify(e, instr["action"], tag, a, lib["root"])
        if kind == "change":
            items.append(_pub(e))
        elif kind == "skip":
            skipped.append(dict(_pub(e), reason=why))
        elif kind == "same":
            same += 1
    new = instr["action"] == "add_tag" and tag not in lib["counts"]
    base.update(tag=tag, tag_input=instr["tag"], new_tag=new, items=items, skipped=skipped, unchanged=same,
                suggest=similar_tags(instr["tag"], lib, instr.get("suggest") or []) if new else [])
    return base


def _rule_rows(lib: dict, where: dict) -> list[dict]:
    """折叠规则命中的条目：按列表行能用的字段判断（organize_rules.row_entry），跟列表里实际归组的结果一致。"""
    from core import organize_rules
    out = []
    for e in lib["entries"]:
        row = organize_rules.row_entry(e["path"], e["title"], e["source"], e.get("url") or "", bool(e.get("paid")))
        if _match(row, where, {}):
            out.append(e)
    out.sort(key=lambda e: e["path"])
    out.sort(key=lambda e: e["date"] or "", reverse=True)
    return out


def _preview_rule(instr: dict, lib: dict) -> dict:
    """fold：会归进这一组的文章（现在库里的；以后新进来的也自动归进来）。delete_rule：要删的那条规则和它现在管着的文章。
    要删的规则已经没有了：抛 OrganizeError。"""
    from core import organize_rules
    rules = organize_rules.load(lib["root"])
    if instr["action"] == "delete_rule":
        rule = next((r for r in rules if r["id"] == instr["rule"]), None)
        if rule is None:
            raise OrganizeError("没有这条规则（可能已经删掉了）")
        name, where = rule["name"], rule["where"]
    else:
        name, where = instr["name"], instr["where"]
    hits = _rule_rows(lib, where)
    out = {"ok": True, "action": instr["action"], "instruction": instr, "name": name, "conditions": describe_where(where),
           "plain": plain_where(where, len(hits)), "matched": len(hits), "examples": [{"title": e["title"], "source": e["source"]} for e in hits[:EXAMPLES]],
           "items": [_pub(e) for e in hits[:QUERY_MAX]]}
    if instr["action"] == "fold":
        same = next((r for r in rules if r["where"] == where), None)
        if same:
            out["exists"] = {"id": same["id"], "name": same["name"]}
    return out


def _merge_check(instr: dict, lib: dict) -> tuple[str, list[str]]:
    a, counts = lib["index"]["aliases"], lib["counts"]
    dst = tags.resolve(instr["dst"], a)
    for s in instr["src"]:
        if s not in counts and s not in a:
            raise OrganizeError(f"库里没有「{s}」这个标签")
        if tags.resolve(s, a) == dst:
            raise OrganizeError(f"「{s}」已经并在「{dst}」下面了")
    return dst, instr["src"]


def _preview_merge(instr: dict, lib: dict) -> dict:
    a, counts = lib["index"]["aliases"], lib["counts"]
    dst, srcs = _merge_check(instr, lib)
    canon = [tags.resolve(s, a) for s in srcs]
    union = {e["path"] for e in lib["entries"] if dst in e["tags"] or any(c in e["tags"] for c in canon)}
    new = dst not in counts and dst not in a
    return {"ok": True, "action": "merge", "instruction": instr, "dst": dst, "new_tag": new,
            "srcs": [{"tag": s, "count": counts.get(c, 0), "via": c if c != s else ""} for s, c in zip(srcs, canon)],
            "dst_count": counts.get(dst, 0), "total": len(union),
            "suggest": similar_tags(instr["dst"], lib, instr.get("suggest") or []) if new else []}


# ---------------------------------------------------------------- 写：剪藏、论文的文件头

def _journal(root: str, writes: dict[str, tuple[str, str]]) -> None:
    """先把这批改写记进 Spark/剪藏/.renames.json 的 rewritten（同 core/cleanup._merge、tools/migrate_feed_articles.py）。
    剪藏、信息文章：clips._journal_folder 给的就是这份。论文：_journal_folder 给的是论文文件夹，但 rewritten 只有
    剪藏这份有人读（clips.migrated_from 读 load_journal(root)，update_journal 也只写这份），所以也记在这里。
    写不进去就一篇都不改。"""
    from tools.migrate_times import merge_rewritten

    def change(journal):
        for vrel, (old, new) in writes.items():
            merge_rewritten(journal["rewritten"], vrel, old, new)
    try:
        clips.update_journal(root, change)
    except clips.JournalError as e:
        raise OrganizeError(f"剪藏的迁移记录写不进去（{e}），文件一篇都没改") from e


def _write_front_batch(root: str, plans: list[tuple[str, str, dict]], skipped: list) -> list[dict]:
    """plans：[(相对 Spark/ 的路径, 改写函数要的东西…)]；在 clips.DOC_LOCK 里算新内容 → 逐篇再比一次内容（刚被别人改过的跳过）
    → 只给比对过的那几篇记迁移记录和标签改写账（记不上就一篇都不改）→ 写（保留修改时间）→ 重写索引。
    返回实际写了的那几条记录。"""
    from tools import migrate_times
    done: list[dict] = []
    with clips.DOC_LOCK:
        writes: dict[str, tuple[str, str, dict]] = {}
        for rel, _kind, ctx in plans:
            vrel = f"{vault.SPARK_DIRNAME}/{rel}"
            full = _safe_full(root, vrel)
            if not full:
                skipped.append({"path": rel, "reason": "路径不在笔记库里，或者是符号链接"})
                continue
            try:
                text = _read_text(full)
                got = ctx["fn"](text)
            except _Skip as why:
                skipped.append({"path": rel, "reason": str(why)})
                continue
            except (OSError, UnicodeDecodeError):
                skipped.append({"path": rel, "reason": "读不出来（或者不是 UTF-8）"})
                continue
            if got is None:
                skipped.append({"path": rel, "reason": ctx.get("noop", "不用改")})
                continue
            new, rec, delta = got
            writes[vrel] = (text, new, rec, delta)
        from core.agent_ops import writer
        edits = [{"path": vrel.split("/", 1)[1], "new": new, "expect": writer.sha(old), "delta": delta, "rec": rec}
                 for vrel, (old, new, rec, delta) in writes.items()]
        got = writer.write_batch(root, edits, journal=True)
        skipped.extend(got["skipped"])
        done = got["done"]
    if done:
        _notify()
    return done


def _notify() -> None:
    try:
        from core import vault_events
        vault_events.notify("tag_edit", "edit")
    except Exception:  # noqa: BLE001  通知发不出去不影响写
        pass


def _front_apply(root: str, rels: list[str], action: str, tag: str, aliases: dict, skipped: list) -> list[dict]:
    def fn_for(rel):
        def fn(text):
            got = _rewrite_front(text, action, tag, aliases)
            if got is None:
                return None
            new, orig, new_line, removed = got
            delta = {"add": [tag], "remove": []} if action == "add_tag" else {"add": [], "remove": [tag]}
            return new, {"path": rel, "store": "front", "tag": tag, "orig_line": orig, "new_line": new_line,
                         "removed": removed}, delta
        return fn
    return _write_front_batch(root, [(r, action, {"fn": fn_for(r), "noop": "已经是这样了"}) for r in rels], skipped)


def _front_undo(root: str, recs: list[dict], action: str, skipped: list) -> list[dict]:
    def fn_for(rec):
        def fn(text):
            new = _unrewrite_front(text, rec, action, rec["tag"])
            # 撤销也是一次改写，记反向的增减
            delta = {"add": [], "remove": [rec["tag"]]} if action == "add_tag" else \
                {"add": list(rec.get("removed") or []), "remove": []}
            return None if new is None else (new, rec, delta)
        return fn
    return _write_front_batch(root, [(r["path"], action, {"fn": fn_for(r), "noop": "已经没有要撤的改动"}) for r in recs],
                              skipped)


# ---------------------------------------------------------------- 标签改写账（手机拿改前那版交来时接回标签）

REWRITES_NAME = "tag-rewrites.json"
REWRITES_PER_DOC = 20   # 每篇只留最近这么多条；不设总数上限、不按时间截。改名、删掉了的篇的记录也不清（没有可靠的信号）


def rewrites_path() -> str:
    """设置目录下（不进笔记库，不同步）。.renames.json 的格式手机要读，不往里加东西。"""
    return os.path.join(tag_chats.settings_dir(), REWRITES_NAME)


def _sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ok_edge(e) -> bool:
    return isinstance(e, dict) and isinstance(e.get("before"), str) and isinstance(e.get("after"), str)


def _rewrite_docs(data: dict) -> dict[str, list[dict]]:
    """账的内容：{路径（相对笔记库）: [{before, after, add, remove}, …（按写入先后）]}，存在 data["docs"]。
    上一版写的是平铺的 data["entries"]（[{path, before, …}]）：读到就按路径归进来。"""
    docs: dict[str, list[dict]] = {}
    raw = data.get("docs")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, list):
                docs[k] = [e for e in v if _ok_edge(e)]
    old = data.get("entries")
    if isinstance(old, list):
        for e in old:
            if _ok_edge(e) and isinstance(e.get("path"), str):
                docs.setdefault(e["path"], []).append({k: e.get(k) for k in ("before", "after", "add", "remove")})
    return {k: v[-REWRITES_PER_DOC:] for k, v in docs.items() if v}


def _record_rewrites(items: list[tuple[str, str, str, dict]]) -> None:
    """记一批文件头改写：[(相对笔记库的路径, 改前全文, 改后全文, {add, remove})]。每篇只留最近 REWRITES_PER_DOC 条。
    写不进去就一篇都不改（跟迁移记录一样，在写文件之前记）。"""
    rows = [{"path": vrel, "before": _sha(old), "after": _sha(new),
             "add": list(d.get("add") or []), "remove": list(d.get("remove") or [])} for vrel, old, new, d in items]
    try:
        _record_edges(rows)
    except tag_chats.StoreError as e:
        raise OrganizeError(f"标签改写账写不进去（{e}），文件一篇都没改") from e


def _record_edges(rows: list[dict]) -> None:
    def change(data):
        docs = _rewrite_docs(data)
        for r in rows:
            lst = docs.setdefault(r["path"], [])
            lst.append({"before": r["before"], "after": r["after"], "add": r["add"], "remove": r["remove"]})
            docs[r["path"]] = lst[-REWRITES_PER_DOC:]
        data["docs"] = docs
        data.pop("entries", None)
    tag_chats.update_store(rewrites_path(), change)


def _apply_delta(text: str, add: list, remove: list, aliases: dict) -> str:
    """在 text 的 tags 行上去掉 remove、加上 add（比较先过别名；已经有的不重复加），别的字节不动。
    没有 tags 行而要加：跟整理时一样加在文件头末尾（_put_tags_line）。文件头认不出就原样返回。"""
    try:
        lines, idx, end = _split_header(text)
    except _Skip:
        return text
    raw = _tag_values(lines[idx]) if idx is not None else []
    vals = list(raw)
    for t in remove:
        r = tags.resolve(t, aliases)
        vals = [x for x in vals if tags.resolve(x, aliases) != r]
    for t in add:
        r = tags.resolve(t, aliases)
        if not any(tags.resolve(x, aliases) == r for x in vals):
            vals.append(t)
    if vals == raw:
        return text
    _put_tags_line(lines, idx, vals)
    return _join(lines, text, end)


def carry_tag_rewrites(root: str, rel: str, text: str, bases: list[str], current: bytes, phone_sha: str = "") -> str:
    """手机交来的一份（text，已经判成跟电脑上某个旧版是同一版，要照写）：把它之后在电脑上做过的标签整理接到它的 tags 行上，
    免得照写时冲掉。rel 相对笔记库根目录；bases 是手机带的指纹（加上它那份内容的指纹）。
    在账里从 bases 出发，顺着 before → after 找到电脑现在这版（current），把沿途的增减依次套上；
    走不到现在这版（中间有别的改写）就只套从 bases 出发能走到的那几步。只改 tags 行；出任何问题都原样返回。
    phone_sha：手机那份的指纹。真的接了：账里再记一条「手机那份 → 写进去的这份」和净增减，手机没下回电脑这版、
    接着在自己那份上改了又交来（base 是它自己那份）时，还能接上。
    只看这篇路径下的记录（每篇留最近 REWRITES_PER_DOC 条）：手机那版比这更早时找不到起点，不接，按手机那份写。
    已知取舍：电脑上去掉了 X、手机在旧版上自己又加了 X，接回时会把 X 再去掉一次（分不出手机的 X 是新加的还是原来就有）。"""
    try:
        data = tag_chats.read_store(rewrites_path())[0] or {}
    except OSError:
        return text
    edges: dict[str, list[dict]] = {}
    for e in _rewrite_docs(data).get(rel, []):
        edges.setdefault(e["before"], []).append(e)
    if not edges:
        return text
    target = hashlib_sha(current)
    start = list(dict.fromkeys(b for b in bases if isinstance(b, str)))
    if target in start:
        return text
    prev: dict[str, Optional[tuple[str, dict]]] = {s: None for s in start}
    queue = list(start)
    while queue and target not in prev:
        h = queue.pop(0)
        for e in reversed(edges.get(h, [])):   # 同一版出发有几条时先走后记的
            if e["after"] not in prev:
                prev[e["after"]] = (h, e)
                queue.append(e["after"])
    path: list[dict] = []
    if target in prev:
        h = target
        while prev[h] is not None:
            h, e = prev[h][0], prev[h][1]
            path.append(e)
        path.reverse()
    else:
        h = next((s for s in start if s in edges), None)
        seen = set(start)
        while h is not None and edges.get(h):
            e = edges[h][-1]
            if e["after"] in seen:
                break
            path.append(e)
            seen.add(e["after"])
            h = e["after"]
    if not path:
        return text
    aliases = tags.load(root)["aliases"]
    out = text
    for e in path:
        out = _apply_delta(out, [t for t in e.get("add") or [] if isinstance(t, str)],
                           [t for t in e.get("remove") or [] if isinstance(t, str)], aliases)
    if out != text and phone_sha:
        before, after = _line_tags(text), _line_tags(out)
        try:
            _record_edges([{"path": rel, "before": phone_sha, "after": _sha(out),
                            "add": [t for t in after if t not in before], "remove": [t for t in before if t not in after]}])
        except (tag_chats.StoreError, OSError):
            pass   # 只是记账：记不上最多下一次接不回
    return out


def _line_tags(text: str) -> list[str]:
    try:
        lines, idx, _end = _split_header(text)
    except _Skip:
        return []
    return _tag_values(lines[idx]) if idx is not None else []


def hashlib_sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- 写：.tags.json 的 docs

def _docs_key(data: dict, paths: list[str]) -> str:
    """这一期在 docs 里记在哪个键下：同 tags.item_tags（主文件；主文件换了时同一期别的文件下记的也认）。"""
    main = tags.main_file(paths)
    return next((k for k in [main] + sorted(p for p in paths if p != main) if k in data["docs"]), main)


def _docs_apply(root: str, entries: list[dict], action: str, tag: str) -> list[dict]:
    recs: list[dict] = []

    def change(data):
        recs.clear()
        a = data["aliases"]
        for e in entries:
            key = _docs_key(data, e["paths"])
            lst = data["docs"].get(key)
            if action == "add_tag":
                if lst and any(tags.resolve(t, a) == tag for t in lst):
                    continue
                data["docs"][key] = list(lst or []) + [tag]
                recs.append({"path": e["path"], "store": "docs", "tag": tag, "key": key, "created": lst is None})
            else:
                removed = [[i, t] for i, t in enumerate(lst or []) if tags.resolve(t, a) == tag]
                if not removed:
                    continue
                data["docs"][key] = [t for t in lst if tags.resolve(t, a) != tag]
                recs.append({"path": e["path"], "store": "docs", "tag": tag, "key": key, "removed": removed})
    try:
        tags._user_update(root, change)
    except tags.TagsError as e:
        raise OrganizeError(str(e)) from e
    return list(recs)


def _docs_undo(root: str, recs: list[dict], skipped: list) -> list[dict]:
    done: list[dict] = []

    def change(data):
        done.clear()
        docs = data["docs"]
        for r in recs:
            key, lst = r["key"], docs.get(r["key"])
            if "removed" in r:
                cur = list(lst or [])
                back = False
                for i, t in sorted(r["removed"], key=lambda x: x[0]):
                    if t not in cur:
                        cur.insert(min(i, len(cur)), t)
                        back = True
                if back:
                    docs[key] = cur
                    done.append(r)
                else:
                    skipped.append({"path": r["path"], "reason": "这个标签已经又加回去了"})
            else:
                if not lst or r["tag"] not in lst:
                    skipped.append({"path": r["path"], "reason": "已经没有这个标签了"})
                    continue
                i = len(lst) - 1 - lst[::-1].index(r["tag"])
                cur = lst[:i] + lst[i + 1:]
                if not cur and r.get("created"):
                    del docs[key]
                else:
                    docs[key] = cur
                done.append(r)
    try:
        tags._user_update(root, change)
    except tags.TagsError as e:
        raise OrganizeError(str(e)) from e
    return list(done)


# ---------------------------------------------------------------- 写：合并（别名）

def _restore_aliases(root: str, before: dict, keys: Optional[list] = None) -> None:
    """别名表里 keys（不给就是全部）这几项换回 before 里的值（before 里没有的去掉）。"""
    def change(data):
        a = data["aliases"]
        for k in (keys if keys is not None else list(dict.fromkeys(list(a) + list(before)))):
            if before.get(k) is None:
                a.pop(k, None)
            elif a.get(k) != before[k]:
                a[k] = before[k]
    tags._user_update(root, change)


def _merge_apply(root: str, instr: dict, lib: dict) -> dict:
    dst, srcs = _merge_check(instr, lib)
    before = dict(tags.load(root)["aliases"])
    touched: list[str] = []   # set_alias 实际改过的键（src 自己，和原来指向 src、被改指过去的那几个）
    try:
        for s in srcs:
            prev = dict(tags.load(root)["aliases"])
            touched.append(s)
            tags.set_alias(s, instr["dst"], root)
            cur = tags.load(root)["aliases"]
            touched += [k for k in dict.fromkeys(list(prev) + list(cur)) if prev.get(k) != cur.get(k)]
    except Exception as e:  # noqa: BLE001  任何一步失败：已经设上的撤回，不留一半；只动这几个键
        try:
            _restore_aliases(root, before, list(dict.fromkeys(touched)))
        except Exception as e2:  # noqa: BLE001
            raise OrganizeError(f"合并没做完（{e}），撤回已设的别名时也出错了（{e2}），请看一下合并关系") from e
        raise OrganizeError(f"合并没做完（{e}），已经设上的几条撤回了，什么都没改") from e
    after = tags.load(root)["aliases"]
    keys = [k for k in dict.fromkeys(list(before) + list(after)) if before.get(k) != after.get(k)]
    return {"aliases_before": {k: before.get(k) for k in keys}, "aliases_after": {k: after.get(k) for k in keys},
            "dst": dst, "src": srcs}


# ---------------------------------------------------------------- 操作记录

def log_path() -> str:
    return os.path.join(tag_chats.settings_dir(), LOG_NAME)


def _ops(data: dict) -> list[dict]:
    raw = data.get("ops")
    return [o for o in raw if isinstance(o, dict) and isinstance(o.get("id"), str)] if isinstance(raw, list) else []


def get_op(op_id: str) -> Optional[dict]:
    try:
        data = tag_chats.read_store(log_path())[0] or {}
    except OSError:
        data = {}
    return next((o for o in _ops(data) if o["id"] == op_id), None)


def _log_op(op: dict) -> None:
    def change(data):
        data["ops"] = (_ops(data) + [op])[-LOG_KEEP:]
    tag_chats.update_store(log_path(), change)


def _mark_undone(op_id: str, now: float) -> None:
    def change(data):
        ops = _ops(data)
        for o in ops:
            if o["id"] == op_id:
                o["undone"], o["undone_at"] = True, now
        data["ops"] = ops
    tag_chats.update_store(log_path(), change)


# ---------------------------------------------------------------- 执行、撤销

def _legacy_apply_instruction(instr: dict, paths: list, root: str = "", now: Optional[float] = None,
                      rule_id: Optional[str] = None, log_id: Optional[str] = None) -> dict:
    """执行一条指令。add_tag、remove_tag：按指令重新筛，只认 paths 里仍然命中、仍然要改的；merge 不看 paths。
    rule_id：fold 存规则时用这个 id（手机交来的 organize_plan，core/organize_remote），别的动作不看。
    log_id：这次在操作记录里的 id（32 位十六进制），不给就新起一个。手机交来的先定好、先记下，事后能凭它找回这次。
    返回 {op（操作记录 id，没改动是 ""）, changed: [路径], skipped: [{path, reason}], warning}。"""
    instr = validate_plan(instr)
    if instr["action"] == "query":
        raise OrganizeError("query 只是列出来看，没有可执行的")
    now = time.time() if now is None else now
    if instr["action"] in RULE_ACTIONS:
        return _apply_rule(instr, root, now, rule_id, log_id)
    lib = _library(root)
    root = lib["root"]
    op = {"id": log_id or uuid.uuid4().hex, "at": now, "action": instr["action"], "op_name": instr["action"],
          "instruction": instr, "undone": False}
    skipped: list[dict] = []
    if instr["action"] == "merge":
        op.update(_merge_apply(root, instr, lib))
        changed = sorted(op["aliases_after"])
    else:
        if not isinstance(paths, list) or len(paths) > PATHS_MAX or not all(isinstance(p, str) for p in paths):
            raise OrganizeError("paths 要是路径列表")
        a = lib["index"]["aliases"]
        tag = tags.resolve(instr["tag"], a)
        want = list(dict.fromkeys(paths))
        hits = {e["path"]: e for e in _hits(lib, instr["where"])}
        front, docs = [], []
        for p in want:
            e = hits.get(p)
            if e is None:
                skipped.append({"path": p, "reason": "按条件重新筛过，已经不命中"})
                continue
            kind, why = _classify(e, instr["action"], tag, a, root)
            if kind != "change":
                skipped.append({"path": p, "reason": why or "已经是这样了"})
            elif e["store"] == "front":
                front.append(p)
            else:
                docs.append(e)
        recs = _front_apply(root, front, instr["action"], tag, a, skipped) if front else []
        warning = ""
        if docs:
            try:
                recs += _docs_apply(root, docs, instr["action"], tag)
            except OrganizeError as e:
                if not recs:
                    raise
                warning = f"播客、演讲、信息文章那部分没写进去：{e}"
        op.update(tag=tag, changes=recs)
        if warning:
            op["warning"] = warning
        changed = [r["path"] for r in recs]
    if not changed:
        return {"op": "", "changed": [], "skipped": skipped, "warning": op.get("warning", "")}
    warning = op.get("warning", "")
    try:
        _log_op(op)
    except (tag_chats.StoreError, OSError) as e:
        warning = (warning + "；" if warning else "") + f"改动已经写了，但操作记录没记上（{e}），这次不能撤销"
        op["id"] = ""
    return {"op": op["id"], "changed": changed, "skipped": skipped, "warning": warning}


def _apply_rule(instr: dict, root: str, now: float, rule_id: Optional[str] = None,
                log_id: Optional[str] = None) -> dict:
    """fold：存一条折叠规则；delete_rule：删掉一条。记进操作记录（撤销就是反过来删、放回去）。
    返回同 apply_instruction，另带 rule（规则 id）。"""
    from core import organize_rules
    try:
        if instr["action"] == "fold":
            rule = organize_rules.add(instr["name"], instr["where"], root, now, rule_id=rule_id)
        else:
            rule = organize_rules.remove(instr["rule"], root)
            if rule is None:
                raise OrganizeError("没有这条规则（可能已经删掉了）")
    except organize_rules.RulesError as e:
        raise OrganizeError(str(e)) from None
    op = {"id": log_id or uuid.uuid4().hex, "at": now, "action": instr["action"], "op_name": instr["action"],
          "instruction": instr, "undone": False, "rule": rule, "changes": []}
    warning = ""
    try:
        _log_op(op)
    except (tag_chats.StoreError, OSError) as e:
        warning = f"规则已经{'存' if instr['action'] == 'fold' else '删'}了，但操作记录没记上（{e}），这次不能撤销"
        op["id"] = ""
    return {"op": op["id"], "changed": [], "skipped": [], "warning": warning, "rule": rule["id"]}


def _legacy_undo_op(op_id: str, root: str = "", now: Optional[float] = None) -> dict:
    """撤销一次操作：对记录里实际改过的路径做反向动作。返回 {restored: [路径或别名], skipped: [{path, reason}]}。"""
    if not isinstance(op_id, str) or not re.fullmatch(r"[0-9a-f]{32}", op_id):
        raise OrganizeError("操作记录 id 写法不对")
    op = get_op(op_id)
    if op is None:
        raise OrganizeError(f"操作记录里没有这次了（只留最近 {LOG_KEEP} 次）")
    if op.get("undone"):
        raise OrganizeError("这次已经撤销过了")
    now = time.time() if now is None else now
    root = root or vault.vault_root()
    skipped: list[dict] = []
    restored: list[str] = []
    if op["action"] in RULE_ACTIONS:
        from core import organize_rules
        rule = op.get("rule") if isinstance(op.get("rule"), dict) else {}
        try:
            if op["action"] == "fold":
                gone = organize_rules.remove(rule.get("id") or "", root)
                ok, why = gone is not None, "这条规则已经不在了（后来删掉了）"
            else:
                ok, why = organize_rules.restore(rule, root), "放不回去：已经有一条一样的规则"
        except organize_rules.RulesError as e:
            raise OrganizeError(str(e)) from None
        (restored if ok else skipped).append(rule.get("id") if ok else {"path": rule.get("name") or "", "reason": why})
        _mark_undone(op_id, now)
        return {"restored": restored, "skipped": skipped}
    if op["action"] == "merge":
        before, after = op.get("aliases_before") or {}, op.get("aliases_after") or {}
        cur = tags.load(root)["aliases"]
        keys = [k for k in after if cur.get(k) == after[k]]
        skipped += [{"path": k, "reason": "这条别名后来又改过，没动"} for k in after if k not in keys]
        if keys:
            try:
                _restore_aliases(root, before, keys)
            except tags.TagsError as e:
                raise OrganizeError(str(e)) from e
        restored = keys
    else:
        recs = [r for r in op.get("changes") or [] if isinstance(r, dict)]
        front = [r for r in recs if r.get("store") == "front"]
        docs = [r for r in recs if r.get("store") == "docs"]
        if front:
            restored += [r["path"] for r in _front_undo(root, front, op["action"], skipped)]
        if docs:
            restored += [r["path"] for r in _docs_undo(root, docs, skipped)]
    _mark_undone(op_id, now)
    return {"restored": restored, "skipped": skipped}


# ---------------------------------------------------------------- 操作注册表的转发（core/agent_ops）
# 旧六项（ACTIONS）照旧走上面的 _legacy_ 函数；别的动作名查注册表（core/agent_ops），查不到就是「不认识的动作」。
# 公开的四个函数名不变，调用方（organize_remote、聊天、测试）不用改。

def _registered(action):
    """不属于旧六项、而且在注册表里登记了的操作；没有返回 None。"""
    if not isinstance(action, str) or action in ACTIONS:
        return None
    from core import agent_ops
    return agent_ops.get(action)


def _op_error(e) -> "OrganizeError":
    return OrganizeError(str(e))


def validate_plan(raw) -> dict:
    """一条指令 → 规范化的指令；不合格抛 OrganizeError。旧六项走原来的校验；别的动作按注册表里它自己的字段校验。"""
    op = _registered(raw.get("action")) if isinstance(raw, dict) else None
    if op is None:
        return _legacy_validate_plan(raw)
    from core import agent_ops
    try:
        return agent_ops.validated(op, raw)
    except agent_ops.OpError as e:
        raise _op_error(e) from None


def preview(instr: dict, lib: dict) -> dict:
    op = _registered(instr.get("action")) if isinstance(instr, dict) else None
    if op is None:
        return _legacy_preview(instr, lib)
    from core import agent_ops
    try:
        return op.preview(instr, {"lib": lib, "root": lib.get("root", "")})
    except agent_ops.OpError as e:
        raise _op_error(e) from None


def apply_instruction(instr: dict, paths: list, root: str = "", now: Optional[float] = None,
                      rule_id: Optional[str] = None, log_id: Optional[str] = None,
                      expect: Optional[dict] = None) -> dict:
    """expect：{路径: 预览时那篇的 sha256}，只有新操作用：对不上的篇跳过。"""
    op = _registered(instr.get("action")) if isinstance(instr, dict) else None
    if op is None:
        return _legacy_apply_instruction(instr, paths, root, now, rule_id, log_id)
    from core import agent_ops
    instr = validate_plan(instr)
    ctx = {"root": root or vault.vault_root(), "now": time.time() if now is None else now, "paths": paths,
           "log_id": log_id or uuid.uuid4().hex, "expect": expect or {}}
    try:
        return op.apply(instr, ctx)
    except agent_ops.OpError as e:
        raise _op_error(e) from None


def undo_op(op_id: str, root: str = "", now: Optional[float] = None) -> dict:
    """撤销一次操作。记录带 op_name 而且不是旧六项：交给注册表里那个操作；注册表里没有（别的版本做的）：说明并拒绝。
    没有 op_name 的老记录、旧六项的记录：原来的撤销。"""
    op = get_op(op_id) if isinstance(op_id, str) and re.fullmatch(r"[0-9a-f]{32}", op_id) else None
    name = op.get("op_name") if isinstance(op, dict) else None
    if not isinstance(name, str) or name in ACTIONS or op.get("undone"):
        return _legacy_undo_op(op_id, root, now)
    from core import agent_ops
    reg = agent_ops.get(name)
    if reg is None:
        raise OrganizeError(f"这次的操作（{name}）是别的版本做的，这个版本不认识，没法撤销")
    now = time.time() if now is None else now
    try:
        got = reg.undo(op, {"root": root or vault.vault_root(), "now": now})
    except agent_ops.OpError as e:
        raise _op_error(e) from None
    _mark_undone(op_id, now)
    return got


# ---------------------------------------------------------------- 模型

PROMPT = """你帮用户整理 Spark 笔记库的标签。笔记库里有剪藏、论文、播客、演讲、信息文章，每篇有若干标签。你看不到正文，也不能直接改文件：你只把用户的意思翻成指令，程序按指令在本地筛出文章、给用户看预览，用户点了「执行」才改。

每次只输出一个 JSON 对象，不写别的字（不写解释，不加代码块）：
{"reply": "给用户看的一两句话", "plans": [指令, …]}

reply 必须有。plans 可以是空列表，最多 8 条，每条是一张独立的指令卡片。
用户的话说不清要整理什么（比如只说「整理一下」），就在 reply 里问清楚，plans 留空；也可以看下面的已有标签和写法相近的标签，直接提出几条合并建议。

先对照下面的全部十二种指令，只要有一种能做，就用它，不要说做不了。（用户说「图标」「icon」「logo」「换个外观」「重新设计」某个来源，用 set_icon；说「改名」「叫法」用 rename_source。）
用户要的事下面的指令都做不到，plans 留空，reply 只写三句：第一句「这个我做不了。」；第二句说缺什么；第三句说替代办法，没有就写「暂时没有替代办法。」。不道歉，不说「我是 AI」，不假装能做。

指令有六种：
{"action": "add_tag", "tag": "标签", "where": {条件}, "suggest": ["已有标签"]}
  给筛出来的条目加标签。
{"action": "remove_tag", "tag": "标签", "where": {条件}}
  从筛出来的条目去掉标签。
{"action": "merge", "src": ["标签1", "标签2"], "dst": "标签", "suggest": ["已有标签"]}
  把 src 里的已有标签都并到 dst，dst 可以是新标签。merge 不带 where。
{"action": "query", "where": {条件}}
  只把筛出来的条目列给用户看，不改任何东西。回答「有多少篇」「有哪些」这类问题用它。
{"action": "fold", "name": "组名", "where": {条件}}
  存一条长期的折叠规则：命中的文章在列表里收成一组，组名就是 name（比如「a16z 投资短讯」），点开才展开；只改显示，不改文章。
  以后新进来的文章命中了也自动归进这一组。用户说「折叠」「收起来」「归成一组」「这类短讯别占地方」时用它。
  fold 的条件只能用 types、domains、source_contains、folder、title_contains。
{"action": "delete_rule", "rule": "规则 id"}
  删掉下面「已有的规则」里的一条。用户说「不要折叠了」「删掉那条规则」时用它。用户问有哪些规则，就在 reply 里列出来，plans 留空。

另外有六种文件类指令。它们先给预览，用户点了「执行」才改，改了都能撤销：
{"action": "set_note", "target": {"kind": "path", "path": "文章或单集路径"}, "note": "备注"}
  给一篇文章或单集写备注，note 给空串就是清除。给整个来源写备注，kind 写 "source"，path 写来源的文件夹（相对 Spark/）。一次只改一个。
{"action": "rename_source", "rel": "来源文件夹（相对 Spark/）", "name": "新的显示名"}
  只改来源在列表里的显示名（1 到 60 字，不含 / 和换行），不改文件夹名。
{"action": "edit_front", "where": {条件}, "key": "title|source|author|published|tldr|lang", "value": "新值"}
  改筛出来的剪藏、论文、信息文章的文件头。一次最多 50 篇。url、clipped、tags、note 这类不能改。
{"action": "replace_text", "where": {条件}, "find": "原文字", "replace": "新文字", "case_sensitive": false}
  把筛出来的剪藏、论文、信息文章正文里的 find 换成 replace，不改划线、批注、读后感、注释、代码块。find 和 replace 不能含换行，各最多 200 字。一次最多 50 篇、500 处。
  edit_front 和 replace_text 不能用在播客单集和演讲上。
{"action": "set_icon", "rel": "来源文件夹（相对 Spark/，写 list_sources 里的 rel）", "candidate": "c1"}
  给一个来源（播客、会议、信息源）换自选图标。程序按来源名画三个候选 c1、c2、c3，用户在卡片上点选，所以你默认写 c1。
  用户说「几个会的图标都重新设计」时，每个会给一条（一轮最多 8 条）；会议的 rel 先用 list_sources 查。图标由程序画：你不能指定颜色、形状和文字，也不能用用户给的图片。
{"action": "clear_icon", "rel": "来源文件夹"}
  去掉自选图标，回到抓来的封面或首字母。

要先看数据再决定时，这一轮可以只回：{"tools": [{"name": "工具名", "args": {…}}, …]}（不带 reply 和 plans）。程序跑完把结果给你，你再回最终的 JSON。一句话里最多要 3 轮。工具都只读：
  list_sources（来源清单）、list_articles（args: where；最多 120 篇，带有没有备注）、count（args: where）、list_tags、
  read_front（args: path；文件头，每项最多 300 字）、read_section（args: path, heading；读文章里一个二级标题下的一节，最多 1500 字，一轮最多 5 次，标题要一字不差，保险箱里的文章读不了）、read_note（args: target）。
  取回来的原文只用来回答这一句，不会存档，也不要在 reply 里整段照抄。

where 里的条件可以组合，全部同时满足才算命中。add_tag、remove_tag 至少写一个条件；query 可以不写（表示全部）：
- types：类型列表，从 clip（剪藏）、paper（论文）、episode（播客）、talk（演讲）、track（信息文章）里选
- domains：网址域名列表，子域名也算。一个网站有几个域名就都写上，比如 Twitter 写 ["x.com", "twitter.com"]
- source_contains：来源名里包含的文字
- folder：文件夹，相对 Spark/，比如 "信息/a16z"
- has_tag：已经有这个标签
- lacks_tag：没有这个标签
- title_contains：标题里包含的文字
- date_from、date_to：日期范围，写 YYYY-MM-DD，两头都算

规则：
1. 标签照用户说的写，可以是新标签。用户要的标签跟已有标签意思相同或写法相近时，照用户的写，把那几个已有标签放进 suggest（只能从下面的已有标签里选，最多 3 个）。
2. 只能用上面这些动作、字段和条件。按正文内容筛、搬文章、删除、星标、联网抓取、执行命令都做不了：在 reply 里说明，plans 留空。
3. 来源名、域名、文件夹尽量照下面清单里的写法。
4. 用户要改前面的某条指令（比如「论文不要算进去」「标签改叫 X」「只要今年的」），就拿「前面给过的指令」里那条的 JSON 改好，作为新的一条放进 plans；没改的指令不要重复给。已执行的不用再给；要反过来做，就给一条相反的指令，或者提醒用户点那条的「撤销」。
5. 今天是 {today}。

已有标签（标签（篇数），按篇数从多到少）：
{vocab}

写法相近的已有标签（程序按字面找的，供参考）：
{similar}

来源名（篇数）：
{sources}

网址域名（篇数）：
{domains}

文件夹（篇数）：
{folders}

已有的规则（id、组名、条件，按先后；一篇命中几条时归第一条）：
{rules}

前面给过的指令和程序按现在重新筛的结果：
{plans}

对话（从早到晚，最后一条是用户刚说的）：
{history}
"""


def _one_line(s, limit: int = 120) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:limit]


def _counted(counter: dict[str, int]) -> str:
    rows = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:LIST_MAX]
    return "、".join(f"{_one_line(k, 60)}（{n}）" for k, n in rows) or "（没有）"


def trim_history(messages: list[dict]) -> list[dict]:
    """带给模型的对话：每条最多 MESSAGE_CHARS 字，最多 HISTORY_MESSAGES 条、合计 HISTORY_CHARS 字，超出截掉最早的（至少留最后一条）。"""
    msgs = [{"role": m["role"], "text": str(m.get("text") or "")[:MESSAGE_CHARS]} for m in messages
            if isinstance(m, dict) and m.get("role") in ("user", "assistant")][-HISTORY_MESSAGES:]
    while len(msgs) > 1 and sum(len(m["text"]) for m in msgs) > HISTORY_CHARS:
        msgs.pop(0)
    return msgs


STATUS_TEXT = {"pending": "还没执行", "applied": "已执行", "undone": "已撤销", "dismissed": "用户不要这条", "invalid": "无效"}


def _plan_summary(plan: dict, lib: dict) -> str:
    """前面一条指令的摘要（给模型）：状态、指令 JSON、按现在重新筛的结果（命中篇数、前几条标题和来源）。"""
    status = plan.get("status") if plan.get("status") in STATUS_TEXT else "pending"
    if status == "applied" and plan.get("op"):
        op = get_op(plan["op"])
        if op and op.get("undone"):
            status = "undone"
    head = f"[{STATUS_TEXT[status]}]"
    if not isinstance(plan.get("instruction"), dict):
        return f"{head} 这条没有采用：{_one_line(plan.get('error'), 200)}"
    try:
        instr = validate_plan(plan["instruction"])
    except OrganizeError as e:
        return f"{head} 这条没有采用：{e}"
    if instr["action"] == "query":
        head = "[只看，不改]"
    body = json.dumps(instr, ensure_ascii=False)
    try:
        pv = preview(instr, lib)
    except OrganizeError as e:
        return f"{head} {body}\n   现在重新筛：{e}"
    if instr["action"] not in ACTIONS:     # 注册表里的新操作：预览自己带一句摘要
        return f"{head} {body}\n   {_one_line(pv.get('summary') or '', 300)}"
    if instr["action"] in RULE_ACTIONS:
        verb = "折叠成一组" if instr["action"] == "fold" else "删掉规则"
        res = f"{verb}「{pv['name']}」：条件 {pv['conditions']}；现在命中 {pv['matched']} 篇"
        if pv["examples"]:
            res += "；例如：" + "；".join(f"《{_one_line(x['title'], 60)}》（{_one_line(x['source'], 30)}）" for x in pv["examples"])
        return f"{head} {body}\n   {res}"
    if instr["action"] == "merge":
        srcs = "、".join(f"「{s['tag']}」{s['count']} 篇" for s in pv["srcs"])
        res = f"合并：{srcs} → 「{pv['dst']}」{pv['dst_count']} 篇，合并后共 {pv['total']} 篇"
    else:
        res = f"条件：{pv['conditions']}；命中 {pv['matched']} 篇"
        if instr["action"] != "query":
            res += f"，要改 {len(pv['items'])} 篇，已经是这样 {pv['unchanged']} 篇，跳过 {len(pv['skipped'])} 篇"
        if pv["examples"]:
            res += "；例如：" + "；".join(f"《{_one_line(x['title'], 60)}》（{_one_line(x['source'], 30)}）" for x in pv["examples"])
    return f"{head} {body}\n   {res}"


def build_prompt(history: list[dict], plans: list[dict], lib: dict, today: str) -> str:
    vocab_rows = sorted(lib["counts"].items(), key=lambda kv: (-kv[1], kv[0]))[:tags.VOCAB_MAX]
    vocab = "、".join(f"{t}（{n}）" for t, n in vocab_rows) or "（还没有）"
    pairs = _similar_pairs([t for t, _n in vocab_rows])
    sources: dict[str, int] = {}
    domains: dict[str, int] = {}
    folders: dict[str, int] = {}
    for e in lib["entries"]:
        if e["source"]:
            sources[e["source"]] = sources.get(e["source"], 0) + 1
        if e["host"]:
            h = e["host"][4:] if e["host"].startswith("www.") else e["host"]
            domains[h] = domains.get(h, 0) + 1
        if e["folder"]:
            folders[e["folder"]] = folders.get(e["folder"], 0) + 1
    ctx = [f"#{i} {_plan_summary(p, lib)}" for i, p in enumerate(plans[-CONTEXT_PLANS:], 1)]
    from core import organize_rules
    rules = "\n".join(f"- {r['id']}「{_one_line(r['name'], 40)}」：{describe_where(r['where'])}"
                      for r in organize_rules.load(lib["root"])) or "（还没有）"
    # 以前拒绝过的回复不带进提示词：小模型会照着自己上一句「这个我做不了」再拒一次，用户重说也没用
    talk = "\n".join(f"{'用户' if m['role'] == 'user' else '智能体'}：{m['text']}" for m in history
                     if not (m['role'] != 'user' and str(m['text']).lstrip().startswith("这个我做不了")))
    fill = {"{today}": today, "{vocab}": vocab, "{similar}": "、".join(f"{x} / {y}" for x, y in pairs) or "（没有）",
            "{sources}": _counted(sources), "{domains}": _counted(domains), "{folders}": _counted(folders),
            "{plans}": "\n".join(ctx) or "（还没有）", "{history}": talk, "{rules}": rules}
    return re.sub("|".join(re.escape(k) for k in fill), lambda m: fill[m.group(0)], PROMPT)


def agent_config() -> Optional[dict]:
    """智能体用的模型：设置里的「智能体后端、模型」；都没设时用内置默认档位（settings.AGENT_DEFAULT_*，
    要有 OpenRouter key），没有 key 就退回全局设置的模型。没配好返回 None。"""
    from core import llm_config, settings
    s = settings.load()["ai"]
    backend, model = s["agent_backend"], s["agent_model"]
    tries = []
    if backend or model:
        if not backend and "/" in model:
            backend = "openrouter"   # 带「厂商/」前缀的名字只有 OpenRouter 认；后端留空时不要落到 Anthropic API
        tries.append({"backend": backend or s["backend"] or "api", "model": model or None})
    else:
        tries.append({"backend": settings.AGENT_DEFAULT_BACKEND, "model": settings.AGENT_DEFAULT_MODEL})
    tries.append({})   # 退回：全局设置
    for t in tries:
        data = {k: v for k, v in t.items() if v}
        if "model" not in data and data.get("backend"):
            data["model"] = settings.model_for(data["backend"])
        try:
            return llm_config.resolve(data, default_backend="api")
        except llm_config.ConfigError:
            continue
    return None


def default_ask() -> Optional[Ask]:
    """设置里的模型（core/llm_config）。是本地 Ollama 时按 core/llm_gate 占闸门，有别的任务在用就不问、报忙。没配好返回 None。"""
    from core import llm as core_llm, llm_config, llm_gate
    cfg = agent_config()
    if cfg is None:
        return None

    def ask(prompt, max_tokens=4000, timeout=180):
        held = llm_gate.try_hold_for(cfg["backend"], cfg.get("api_base") or "")
        if held is None:
            raise OrganizeError(llm_gate.BUSY_MESSAGE)
        with held:
            return core_llm.complete(prompt, cfg["backend"], api_key=cfg["api_key"], model=cfg["model"],
                                     api_base=cfg["api_base"], max_tokens=max_tokens, timeout=timeout)
    return ask


# ---------------------------------------------------------------- 对话（接口用）

# 「停下」（设计文档 3.5）：页面发话时带一个 turn（每句话一个），点了停下就把它记在这里。
# 模型后来才回的那一轮不记进对话。停下前模型已经回来、这一轮已经记下的，照常保留。
TURN_RE = re.compile(r"[A-Za-z0-9-]{8,64}")
STOP_KEEP_SECONDS = 600      # 记着的停下最多留多久（模型最长等 180 秒，留够余量）
_stopped: dict = {}
_stopped_lock = threading.Lock()


def stop_turn(turn: str, now: Optional[float] = None) -> bool:
    """记下「这一轮不要了」。turn 写法不对返回 False。"""
    if not isinstance(turn, str) or not TURN_RE.fullmatch(turn):
        return False
    now = time.time() if now is None else now
    with _stopped_lock:
        for k in [k for k, t in _stopped.items() if now - t > STOP_KEEP_SECONDS]:
            del _stopped[k]
        _stopped[turn] = now
    return True


def _take_stopped(turn: Optional[str]) -> bool:
    if not turn:
        return False
    with _stopped_lock:
        return _stopped.pop(turn, None) is not None

def _err(e: Exception) -> OrganizeError:
    return e if isinstance(e, OrganizeError) else OrganizeError(str(e))


def _all_plans(chat: dict) -> list[dict]:
    return [p for m in chat["messages"] if isinstance(m, dict) and isinstance(m.get("plans"), list)
            for p in m["plans"] if isinstance(p, dict)]


def chat(text: str, chat_id: Optional[str] = None, root: str = "", ask: Optional[Ask] = None,
         now: Optional[float] = None, turn: Optional[str] = None) -> dict:
    """用户说一句：带上这段对话的历史和前面指令的摘要问模型，记下这一轮，返回整段对话（plan 按现在重新筛过）。
    模型没回上来、回的不是约定的 JSON：抛 OrganizeError，这一轮不记。
    turn：页面给这句话的编号；等模型时用户点了「停下」（stop_turn），模型回来后这一轮不记，抛 OrganizeError。"""
    if not isinstance(text, str) or not text.strip():
        raise OrganizeError("先说点什么")
    text = text.strip()
    if len(text) > MESSAGE_CHARS:
        raise OrganizeError(f"一条最多 {MESSAGE_CHARS} 字")
    now = time.time() if now is None else now
    try:
        prev = tag_chats.get_chat(chat_id, now) if chat_id is not None else None
    except tag_chats.StoreError as e:
        raise _err(e) from e
    if chat_id is not None and prev is None:
        raise OrganizeError("找不到这段对话（可能已经清除了）")
    history = trim_history((prev["messages"] if prev else []) + [{"role": "user", "text": text}])
    lib = _library(root)
    prompt = build_prompt(history, _all_plans(prev) if prev else [], lib, datetime.fromtimestamp(now).date().isoformat())
    ask = ask or default_ask()
    if ask is None:
        raise OrganizeError("没配好模型，去设置里填好再用")
    try:
        answer = ask(prompt, max_tokens=4000, timeout=180)
    except OrganizeError:
        raise
    except Exception as e:  # noqa: BLE001
        raise OrganizeError(f"模型没回上来：{e}") from e
    if _take_stopped(turn):
        raise OrganizeError("已停下，这一轮没有记下")
    from core.agent_ops import tools as agent_tools
    shown: list[str] = []
    tool_ctx: dict = {"root": lib["root"], "lib": lib}
    for _round in range(agent_tools.TOOL_ROUNDS):
        calls = _tool_request(answer)
        if calls is None:
            break
        if "budget" not in tool_ctx:
            # 取数结果并入对话后，历史加数据合计不超过 HISTORY_CHARS：先给数据留 TOOL_MIN 字，历史超了就截最早的
            while len(history) > 1 and sum(len(m["text"]) for m in history) > HISTORY_CHARS - agent_tools.TOOL_MIN:
                history.pop(0)
            prompt = build_prompt(history, _all_plans(prev) if prev else [], lib,
                                  datetime.fromtimestamp(now).date().isoformat())
            tool_ctx["budget"] = max(0, HISTORY_CHARS - sum(len(m["text"]) for m in history))
        results, lines = agent_tools.run_round(calls, tool_ctx)
        shown += [x for x in lines if x not in shown]
        prompt += ("\n\n你要的数据（只用于这一句，不会存档）：\n" + results +
                   "\n\n请据此回最终的 JSON（带 reply 和 plans）。" +
                   ("" if _round + 1 < agent_tools.TOOL_ROUNDS else "不能再要数据了。"))
        try:
            answer = ask(prompt, max_tokens=4000, timeout=180)
        except OrganizeError:
            raise
        except Exception as e:  # noqa: BLE001
            raise OrganizeError(f"模型没回上来：{e}") from e
        if _take_stopped(turn):
            raise OrganizeError("已停下，这一轮没有记下")
    reply, raw_plans, dropped = parse_reply(answer)
    said = reply
    if shown:      # 读过的原文不进存档：对话里只留一句「读了《标题》的某节」
        reply = "\n".join(shown) + "\n" + reply
    stored = []
    for p in raw_plans:
        pid = tag_chats.new_plan_id()
        try:
            instr = validate_plan(p)
            if instr["action"] == "set_note" and "base_note" not in instr:
                # 备注的旧值在生成计划这一刻记下：执行时别处改过就不覆盖（规格 §6.4 set_note）
                from core.agent_ops import files as agent_files
                instr["base_note"] = agent_files._read_note(instr["target"], lib["root"])
            stored.append({"id": pid, "instruction": instr, "status": "pending", "op": ""})
        except OrganizeError as e:
            stored.append({"id": pid, "instruction": None, "status": "invalid", "op": "", "error": str(e),
                           "raw": _one_line(json.dumps(p, ensure_ascii=False), 300)})
    if dropped:
        reply += f"\n（模型给了超过 {MAX_PLANS} 条指令，多出的 {dropped} 条没有采用）"
    _note_cannot(text, said, stored)
    try:
        cid = tag_chats.append_turn(chat_id, text, reply, stored, now=now)
    except tag_chats.StoreError as e:
        raise _err(e) from e
    return view_chat(cid, lib["root"], now)


def _tool_request(answer: str) -> Optional[list]:
    """模型这一轮只是在要数据：回复是 {"tools": [...]}，没有 reply 和 plans。不是就返回 None（走正常解析）。"""
    s = str(answer or "").strip()
    m = _FENCE_RE.fullmatch(s)
    if m:
        s = m.group(1).strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    # 小模型常把「好的，我先查一下」的 reply 和 tools 写在一起：有 tools 又没有 plans，就当作要数据（reply 丢掉，最终回复在下一轮）
    if isinstance(obj, dict) and isinstance(obj.get("tools"), list) and obj["tools"] \
            and not obj.get("plans"):
        return obj["tools"]
    return None


CANNOT_LEAD = "这个我做不了"


def _note_cannot(text: str, reply: str, stored: list) -> None:
    """用户要的事做不到：记进「做不到」清单（core/agent_cannot）。两种情况：模型自己说做不了；模型给了注册表里没有的动作。
    清单写不进去不影响对话。只记用户说的话和一句原因，不记文章内容。"""
    from core import agent_cannot
    why, alt = "", ""
    if reply.startswith(CANNOT_LEAD) and not stored:
        parts = [x for x in re.split(r"(?<=[。！？])", reply.replace("\n", "")) if x.strip()]
        why = parts[1] if len(parts) > 1 else ""
        alt = parts[2] if len(parts) > 2 else ""
    else:
        bad = [x for x in stored if x["status"] == "invalid" and "不认识的动作" in (x.get("error") or "")]
        if not bad:
            return
        why = "指令里的动作没有登记：" + str(bad[0]["error"])
    try:
        agent_cannot.record(text, why, alt)
    except agent_cannot.CannotError:
        pass


def _plan_view(p: dict, lib_get) -> dict:
    out = {"id": p.get("id"), "status": p.get("status") or "pending", "op": p.get("op") or ""}
    if not isinstance(p.get("instruction"), dict):
        out.update(error=p.get("error") or "这条没有采用", raw=p.get("raw") or "")
        return out
    if out["status"] == "applied" and out["op"]:
        op = get_op(out["op"])
        if op is None:
            out["op_missing"] = True
        else:
            out["changed"] = len(op.get("changes") or op.get("aliases_after") or []) or int(op.get("n_changed") or 0)
            if op.get("undone"):
                out["status"] = "undone"
    try:
        out["preview"] = preview(validate_plan(p["instruction"]), lib_get())
    except OrganizeError as e:
        out["error"] = f"按现在的笔记库重新筛：{e}"
        out["instruction"] = p["instruction"]
    return out


def view_chat(chat_id: str, root: str = "", now: Optional[float] = None) -> dict:
    """一段对话，plan 卡片由服务端按存下的指令现在重新筛（不用存下的命中结果）。超龄的对话取不到。"""
    try:
        c = tag_chats.get_chat(chat_id, now)
    except tag_chats.StoreError as e:
        raise _err(e) from e
    if c is None:
        raise OrganizeError("找不到这段对话（可能已经清除了）")
    cache: dict = {}

    def lib_get():
        if "lib" not in cache:
            cache["lib"] = _library(root)
        return cache["lib"]

    msgs = []
    for m in c["messages"]:
        if not isinstance(m, dict):
            continue
        row = {"role": m.get("role"), "text": m.get("text") or "", "at": m.get("at") or 0}
        if isinstance(m.get("plans"), list):
            row["plans"] = [_plan_view(p, lib_get) for p in m["plans"] if isinstance(p, dict)]
        msgs.append(row)
    return {"id": c["id"], "created_at": c.get("created_at") or 0, "updated_at": c.get("updated_at") or 0, "messages": msgs}


def apply_plan(chat_id: str, plan_id: str, paths: list, root: str = "", now: Optional[float] = None,
               expect: Optional[dict] = None) -> dict:
    """执行对话里的一条指令（指令取服务端存的那份，不用前端传的）。返回 {result, chat}。"""
    try:
        plan = tag_chats.get_plan(chat_id, plan_id, now)
    except tag_chats.StoreError as e:
        raise _err(e) from e
    if plan.get("status") not in ("pending", "undone"):
        raise OrganizeError({"applied": "这条已经执行过了", "dismissed": "这条已经不要了", "invalid": "这条没有采用，不能执行"}
                            .get(plan.get("status"), "这条不能执行"))
    result = apply_instruction(plan.get("instruction"), paths, root, now, expect=expect)
    if result["op"]:
        tag_chats.set_plan(chat_id, plan_id, now, status="applied", op=result["op"])
    return {"result": result, "chat": view_chat(chat_id, root, now)}


def undo_plan(chat_id: str, plan_id: str, root: str = "", now: Optional[float] = None) -> dict:
    try:
        plan = tag_chats.get_plan(chat_id, plan_id, now)
    except tag_chats.StoreError as e:
        raise _err(e) from e
    if plan.get("status") != "applied" or not plan.get("op"):
        raise OrganizeError("这条还没执行，没有可撤销的")
    result = undo_op(plan["op"], root, now)
    tag_chats.set_plan(chat_id, plan_id, now, status="undone")
    return {"result": result, "chat": view_chat(chat_id, root, now)}


def dismiss_plan(chat_id: str, plan_id: str, root: str = "", now: Optional[float] = None) -> dict:
    try:
        plan = tag_chats.get_plan(chat_id, plan_id, now)
        if plan.get("status") != "pending":
            raise OrganizeError("只有还没执行的指令能选「不要这条」")
        tag_chats.set_plan(chat_id, plan_id, now, status="dismissed")
    except tag_chats.StoreError as e:
        raise _err(e) from e
    return {"chat": view_chat(chat_id, root, now)}


def use_tag(chat_id: str, plan_id: str, tag: str, root: str = "", now: Optional[float] = None) -> dict:
    """「改用 X」：把还没执行的 add_tag 的 tag、merge 的 dst 换成用户点的已有标签，重新预览。"""
    try:
        plan = tag_chats.get_plan(chat_id, plan_id, now)
    except tag_chats.StoreError as e:
        raise _err(e) from e
    instr = plan.get("instruction")
    if plan.get("status") != "pending" or not isinstance(instr, dict):
        raise OrganizeError("只有还没执行的指令能换标签")
    instr = dict(instr)
    if instr.get("action") == "add_tag":
        instr["tag"] = tag
    elif instr.get("action") == "merge":
        instr["dst"] = tag
    else:
        raise OrganizeError("这条指令没有可换的标签")
    instr["suggest"] = []
    instr = validate_plan(instr)
    lib = _library(root)
    if tags.resolve(_tag_arg(tag, "tag"), lib["index"]["aliases"]) not in lib["counts"]:
        raise OrganizeError(f"库里没有「{tag}」这个标签")
    tag_chats.set_plan(chat_id, plan_id, now, instruction=instr)
    return {"chat": view_chat(chat_id, root, now)}
