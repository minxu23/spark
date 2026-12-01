"""
复盘：三种，都由电脑上的 Spark 生成，写进笔记库 output/复盘/（迁移后 Spark/报告/复盘/，见 core/output_layout；阅读页、手机书架的「报告」里都能看）。

- 阅读复盘（reading）：一段时间里电脑和手机上读过什么（core/readlog.py 汇总的阅读记录）、
  读的那些单集的小结和「我的高亮」，归纳收获、反复出现的话题；只写读过的，新进来但没读的只在开头记个数。
- 主题来龙去脉（topic）：按主题检索笔记（跟 Notes2Insight 同一套检索），按时间排开，
  写时间线、说法怎么变、分歧和转折点。
- 观点检验（claims）：从较早的单集里摘出嘉宾的判断和预测，对照之后进来的内容，
  逐条看应验了、部分应验、被推翻还是尚无定论。
- 剪藏复盘（clips）：一段时间里自己在手机上存下的文章（Spark/剪藏/，见 core/clips.py），归成几个话题、
  各自的要点、跟以前比关注点怎么变的、笔记库里相关的新内容、接下来值得追的问题。手机上同一套提示词（ReviewRunner.swift）。

- 主题综述（tag）：一个标签下最近的 40 篇（core/tags.py），合起来讲什么、互相印证、分歧、可追问的。只从主题页进。
  手机上同一套提示词（ReviewRunner.swift、TagReviewPrompt.swift）。
- 讨论（discuss）：和笔记库多轮问答，存下来的一篇（core/discuss.py）。不走 run()，只在复盘列表里认它。

材料都取自处理记录里的小结（.manifest.json），不重新读整篇文字记录，一次复盘只调一两次模型。
检索直接调 Notes2Insight 的服务函数（core/services/notes_run.search），跟页面上「按主题检索」结果一致。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from typing import Any, Callable, Optional

from core import annotations, atomic
from core import clips
from core import layout
from core import llm as core_llm
from core import llm_config
from core import manifest as core_manifest
from core import readlog
from core import remote_tasks
from core import settings as core_settings
from core import tags
from core import track_translate
from core import vault

OUT_SUBDIR = "复盘"
KINDS = ("reading", "topic", "claims", "clips", "picked", "tag", "discuss")
KIND_LABELS = {"reading": "阅读复盘", "topic": "主题来龙去脉", "claims": "观点检验", "clips": "剪藏复盘",
               "picked": "剪藏综合小结", "tag": "主题综述", "discuss": "讨论"}
MAX_READ_ITEMS = 60
MAX_UNREAD_ITEMS = 25
MAX_TOPIC_ITEMS = 30
MAX_TAG_ITEMS = 40
MAX_OLD_ITEMS = 25
MAX_NEW_ITEMS = 40
MAX_CLIP_ITEMS = 60
MAX_RELATED_ITEMS = 20
MAX_PICKED = clips.MAX_PICKED
PICKED_BUDGET = 60_000      # 挑出来的几篇正文加起来给模型多少字

Progress = Callable[[str], None]


class ReviewError(RuntimeError):
    pass


def out_dir() -> str:
    """复盘写到 <报告根>/复盘：没迁移是 output/复盘，迁移过是 Spark/报告/复盘（报告根见 core/output_layout）。"""
    return os.path.join(vault.reports_dir(), OUT_SUBDIR)


# ---------------------------------------------------------------- 笔记库索引

def _date_of(row: dict, files: list[str]) -> str:
    d = str((row.get("entry") or {}).get("publish_date") or "")
    if re.fullmatch(r"\d{8}", d):
        return d
    for f in files:
        m = re.match(r"(\d{8})", os.path.basename(f))
        if m:
            return m.group(1)
    return ""


def build_index(root: str = "") -> dict:
    """{"items": {(节目文件夹, 条目id): 信息}, "by_path": {文件相对路径: key}}，相对路径都相对笔记库。"""
    root = root or vault.vault_root()
    items: dict[tuple, dict] = {}
    by_path: dict[str, tuple] = {}
    spark = vault.spark_dir(root)
    # 节目文件夹（新布局 会议/X、播客/Y，老布局根目录的 X）和信息订阅文件夹（信息/、信息跟进/），规则在 core/layout
    for rel in layout.show_dirs(spark) + layout.track_dirs(spark):
        folder = os.path.join(spark, *rel.split("/"))
        if not os.path.isfile(os.path.join(folder, ".manifest.json")):
            continue
        folder_rel = os.path.relpath(folder, root).replace(os.sep, "/")
        try:
            m = core_manifest.load(folder)
        except core_manifest.ManifestCorrupt:
            continue
        track = layout.layer_of(rel) == "track"
        for key, row in (m.get("entries") or {}).items():
            if not isinstance(row, dict) or not row.get("ok"):
                continue
            entry = row.get("entry") or {}
            eid = str(entry.get("id") or key)
            files = [f"{folder_rel}/{row[k]}" for k in ("note_relative_path", "speech_relative_path", "relative_path")
                     if isinstance(row.get(k), str) and row[k]]
            summary = row.get("summary") if isinstance(row.get("summary"), dict) else {}
            k = (folder_rel, eid)
            items[k] = {
                "show": os.path.basename(folder), "folder": folder_rel, "entry": eid,
                "title": str(entry.get("title") or eid), "date": _date_of(row, files),
                "tldr": str(summary.get("tldr") or ""), "body": str(summary.get("body") or ""),
                "note": f"{folder_rel}/{row['note_relative_path']}" if row.get("note_relative_path") else "",
                "updated_at": str(row.get("updated_at") or ""), "kind": "track" if track else (m.get("content_type") or "summit"),
            }
            for f in files:
                by_path[f] = k
    return {"items": items, "by_path": by_path, "root": root}


def _highlights(root: str, note_rel: str) -> list[str]:
    if not note_rel:
        return []
    try:
        with open(os.path.join(root, note_rel), encoding="utf-8") as f:
            sec = vault.highlights_section(f.read())
    except OSError:
        return []
    return [ln[2:].strip() for ln in sec.splitlines() if ln.startswith("- ")]


def _fmt_date(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if re.fullmatch(r"\d{8}", d or "") else "日期不详"


def zh_date(d) -> str:
    """「2026年11月29日」。复盘里的日期都带年：过一阵子再看，光写「11月29日」分不出是哪一年。
    手机上同一套：ReviewLead.zhDate（apps/mobile-ios/Spark/ReviewLead.swift）。"""
    return f"{d.year}年{d.month}月{d.day}日"


def zh_stamp(now: Optional[datetime] = None) -> str:
    """「2026年11月29日 08:30」：复盘和保存的讨论里「生成时间」的写法。手机上同一套：ReviewLead.zhStamp。"""
    now = now or datetime.now()
    return f"{zh_date(now)} {now.hour:02d}:{now.minute:02d}"


def _zh_compact(d: str) -> str:
    """yyyymmdd → 「2026年3月1日」；不是 8 位数字就返回空串。"""
    if not re.fullmatch(r"\d{8}", d or "") or not (1 <= int(d[4:6]) <= 12 and 1 <= int(d[6:]) <= 31):
        return ""
    return f"{int(d[:4])}年{int(d[4:6])}月{int(d[6:])}日"


def period_text(lo: datetime, hi: datetime, days: int) -> str:
    """复盘的时间范围：「2026年11月22日到11月29日（近 7 天）」；跨年两头都写年。"""
    end = f"{hi.month}月{hi.day}日" if lo.year == hi.year else zh_date(hi)
    return f"{zh_date(lo)}到{end}（近 {days} 天）"


# 导语：标题和元信息之后、正文之前的一段话，说清这份复盘回顾的是什么。不经过模型，由这里直接拼；
# 元信息列表在阅读页里默认折叠，这一段不在列表里，打开就看得到。手机上同一套：ReviewLead.swift
def lead_reading(period: str, read_total: int, unread_total: int) -> str:
    more = f"，另有 {unread_total} 篇新收录的内容未读" if unread_total else ""
    return f"本复盘回顾 {period}的阅读：共读 {read_total} 篇{more}。"


def lead_clips(period: str, count: int) -> str:
    return f"本复盘回顾 {period}收录的剪藏：共 {count} 篇。"


def lead_tag(tag: str, count: int, written: str, first: str = "", last: str = "") -> str:
    span = f"（发表于 {first} 至 {last}）" if first and last else ""
    return f"本综述的主题是「{tag}」，依据 {count} 篇材料{span}，写于 {written}。"


def _zh_span(span: str) -> str:
    """「2026-06-05 到 2026-10-27」→「2026年6月5日 至 2026年10月27日」：导语里的日期都用这一种写法。
    不是这个样子的部分原样留着。"""
    return " 至 ".join(_zh_compact(p.replace("-", "")) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p) else p
                      for p in span.split(" 到 "))


def lead_topic(topic: str, count: int, span: str, written: str) -> str:
    return f"本复盘的主题是「{topic}」，依据 {count} 篇材料（时间跨度 {_zh_span(span)}），写于 {written}。"


def lead_picked(count: int, written: str) -> str:
    return f"本复盘针对选定的 {count} 篇内容，写于 {written}。"


def lead_claims(topic: str, cutoff: str, old: int, new: int, claims: int, written: str) -> str:
    """观点检验。cutoff：「2026年5月30日」这样的写法（_zh_compact）。"""
    about = f"关于「{topic}」的" if topic else "的"
    return (f"本检验取 {cutoff}以前{about} {old} 篇内容，摘出 {claims} 条判断，"
            f"对照此后的 {new} 篇逐条核对，写于 {written}。")


def _cut(text: str, n: int) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "……"


def _source(it: dict) -> str:
    return f"《{it['title']}》（{it['show']}，{_fmt_date(it['date'])}）"


# ---------------------------------------------------------------- 模型

_STYLE = """写法要求：
- 用平实的中文，像给自己写的读书笔记。不要开场白和收尾总结，不写「值得注意的是」「总的来说」「综上所述」「不难看出」这类套话，不用排比和感叹。
- 每个判断后面括号注明出处：节目名和标题（材料里给的那个）。材料里没有的事实不要补，不确定的就说不确定。
- 用 Markdown：二级标题分节，下面用短段落或列表。不要表格以外的花样格式，不要 emoji。"""


def _llm(prompt: str, max_tokens: int = 8000) -> str:
    try:
        cfg = llm_config.resolve({}, default_backend="api")
    except llm_config.ConfigError as e:
        raise ReviewError(str(e)) from e
    model = core_settings.get(f"ai.overall_models.{cfg['backend']}") or cfg["model"]
    try:
        return core_llm.complete(prompt, cfg["backend"], api_key=cfg["api_key"], model=model,
                                 api_base=cfg["api_base"], max_tokens=max_tokens, timeout=1200)
    except core_llm.LLMError as e:
        raise ReviewError(f"模型调用失败：{e}") from e


def _search(topic: str, progress: Progress) -> list[dict]:
    """Notes2Insight 的主题检索，返回候选（path 相对笔记库、relevance）。
    经 core/services/direct 直接调服务函数（core/services/notes_run），交给 remote_tasks.Runner 原样处理
    （Busy、TaskError 和那句话都同手机任务）。"""
    from core.services.direct import DIRECT   # 延迟导入：direct 经 review_run 导入本模块
    progress("按主题检索笔记")
    runner = remote_tasks.Runner(DIRECT, _Quiet(progress))
    result = runner._search({"topic": topic})
    if result.get("need_choice"):
        senses = result.get("senses") or []
        if senses:
            result = runner._search({"topic": topic, "sense": senses[0]})
    return result.get("candidates") or []


class _Quiet:
    """remote_tasks.Runner 要的进度对象，转成复盘自己的进度文字。"""

    def __init__(self, progress: Progress):
        self.progress = progress
        self.comment_id = 0

    def update(self, text: str, *, force: bool = False, **extra) -> None:
        self.progress(text)


def _items_for_paths(index: dict, paths: list[str]) -> list[dict]:
    seen, out = set(), []
    for p in paths:
        k = index["by_path"].get(p)
        if k and k not in seen:
            seen.add(k)
            out.append(index["items"][k])
    return out


# ---------------------------------------------------------------- 阅读复盘

def _pull_phone_reads(progress: Progress) -> str:
    """复盘前把手机走 GitHub 交上来的阅读记录拉一遍。拉不到不影响复盘，返回原因。"""
    slug, tok = remote_tasks.repo_slug(), remote_tasks.token()
    if not (slug and tok):
        return ""
    progress("拉手机上的阅读记录")
    try:
        gh = remote_tasks.GitHub(slug, tok)
        readlog.pull_github(gh, gh.me())
        return ""
    except remote_tasks.TaskError as e:
        return f"手机经 GitHub 交上来的阅读记录这次没拉到（{e}），只用了已经收到的"


def reading_material(index: dict, since: float, until: float) -> dict:
    events = sorted(readlog.load(since, until), key=lambda e: e["at"])
    reads: dict[Any, dict] = {}
    for ev in events:
        if ev.get("show") and ev.get("entry"):
            k = (ev["show"], ev["entry"])
        else:
            k = index["by_path"].get(ev.get("path") or "") or ("doc", ev.get("path") or "")
        it = index["items"].get(k)
        if it is None:
            path = ev.get("path") or ""
            if not path.endswith(".md"):
                continue
            it = {"show": os.path.dirname(path).split("/")[-1] or "笔记库", "title": os.path.basename(path)[:-3],
                  "date": "", "tldr": "", "body": "", "note": "", "folder": "", "entry": path}
        r = reads.setdefault(k, {"item": it, "first": ev["at"], "sources": set(), "kinds": set()})
        r["sources"].add(ev["source"])
        if ev.get("kind"):
            r["kinds"].add(ev["kind"])
    lo, hi = time.strftime("%Y%m%d", time.localtime(since)), time.strftime("%Y%m%d", time.localtime(until))
    unread = [it for k, it in index["items"].items()
              if k not in reads and lo <= (it["date"] or it["updated_at"][:10].replace("-", "")) <= hi]
    unread.sort(key=lambda it: it["date"], reverse=True)
    read_list = sorted(reads.values(), key=lambda r: r["first"])
    return {"reads": read_list[:MAX_READ_ITEMS], "read_total": len(read_list),
            "phone": sum(1 for r in read_list if "phone" in r["sources"]),
            "desktop": sum(1 for r in read_list if "desktop" in r["sources"]),
            "unread": unread[:MAX_UNREAD_ITEMS], "unread_total": len(unread)}


# 复盘的标题：让模型在第一行写 TITLE:，说清这一份讲的是什么（只写时间段、只写检索词，
# 书架上一排看过去分不出哪份是哪份）。手机 ReviewRunner 同一套
READING_TITLE_RULE = ("第一行写：TITLE: <这段时间主要读的是什么，一个短语，不超过 16 字，挑分量最重的一两个话题，"
                      "比如「AI 安全与芯片出口」；不写时间，不带书名号和句号>")
CLIPS_TITLE_RULE = ("第一行写：TITLE: <这段时间主要在关注什么，一个短语，不超过 16 字，挑存得最多、最上心的一两个话题，"
                    "比如「机器人量产与具身智能」；不写时间，不带书名号和句号>")


def topic_title_rule(topic: str) -> str:
    return (f"第一行写：TITLE: <一个短语点出「{topic}」这条线是怎么走的，必须带上「{topic}」，不超过 24 字，"
            f"比如「{topic} 从理论设想走到实验验证」；不带书名号和句号>")


def reading_prompt(mat: dict, root: str, period: str) -> str:
    blocks = []
    for i, r in enumerate(mat["reads"], 1):
        it = r["item"]
        hl = _highlights(root, it.get("note", ""))
        how = "、".join(sorted({"note": "小结", "speech": "整理稿", "transcript": "文字记录", "article": "原文",
                                 "doc": "全文"}.get(k, k) for k in r["kinds"])) or "打开过"
        deep = bool(hl) or bool(r["kinds"] & {"speech", "transcript", "article", "doc"})
        part = [f"[{i}] {_source(it)}　读了：{how}" + ("（读得深）" if deep else "（只看了小结）")]
        if it["tldr"]:
            part.append(f"一句话：{it['tldr']}")
        if hl:
            part.append("我的高亮：\n" + "\n".join(f"- {h}" for h in hl[:12]))
        if it["body"]:
            part.append("小结摘录：\n" + _cut(it["body"], 900))
        blocks.append("\n".join(part))
    return f"""你在帮我做一次阅读复盘，时间范围是{period}。下面是这段时间我读过的内容（按第一次打开的先后排）。

这份复盘回顾的是我读了什么，不是这段时间新出了什么：只根据「读过的」来写，不要写成新内容清单。标着「读得深」的（读了整理稿、文字记录、全文，或者划了高亮）是重点，「只看了小结」的一笔带过。

{READING_TITLE_RULE}
从第二行开始写这几节：
## 这段时间读了什么
按话题归成几组（不按节目），每组一两句话说清楚我在读什么、读到多深，列出对应的篇目。
## 主要收获
挑出最有分量的 5 到 8 条认识或事实，每条一两句，注明出处。我划过高亮的地方优先，其次是读得深的。
## 反复出现的话题和分歧
哪些话题在不同节目里反复被提到，各方说法一致还是有分歧。

{_STYLE}

===== 读过的（共 {mat['read_total']} 篇，下面列了 {len(mat['reads'])} 篇）=====
{chr(10).join(blocks) or '（这段时间没有阅读记录）'}
"""


# ---------------------------------------------------------------- 主题来龙去脉

def topic_prompt(topic: str, items: list[dict]) -> str:
    items = sorted(items, key=lambda it: it["date"] or "99999999")
    blocks = []
    for i, it in enumerate(items, 1):
        part = [f"[{i}] {_source(it)}"]
        if it["tldr"]:
            part.append(f"一句话：{it['tldr']}")
        if it["body"]:
            part.append(_cut(it["body"], 1000))
        blocks.append("\n".join(part))
    return f"""下面是我笔记库里跟「{topic}」相关的内容，按时间先后排列。请复盘这个主题的来龙去脉。

{topic_title_rule(topic)}
从第二行开始写这几节：
## 时间线
按时间列出关键节点：谁在什么时候说了什么、发生了什么，一条一行，注明出处。
## 说法是怎么变的
早期的主流看法是什么，后来哪里变了、因为什么变的。
## 分歧和转折点
各方在哪些问题上意见不同；哪些事件或数据改变了讨论的方向。
## 现在的共识和悬而未决的问题
到最近这批材料为止，哪些已经比较确定，哪些还在争。

{_STYLE}

===== 材料（共 {len(items)} 篇）=====
{chr(10).join(chr(10) + b for b in blocks)}
"""


# ---------------------------------------------------------------- 主题综述（只从主题页进，复盘页的类型里没有它）

TAG_TYPE_LABELS = {"clip": "剪藏", "paper": "论文", "episode": "播客", "talk": "演讲", "track": "信息"}


def tag_title_rule(tag: str) -> str:
    return (f"第一行写：TITLE: <一个短语点出「{tag}」这批内容合起来讲的是什么，必须带上「{tag}」，不超过 24 字，"
            f"比如「{tag} 的几条主线和分歧」；不带书名号和句号>")


def tag_limit_note(total: int) -> str:
    return f"这个主题共 {total} 篇，这里只读了最近 {MAX_TAG_ITEMS} 篇"


def tag_material(tag: str, index: dict, root: str = "") -> tuple[list[dict], int]:
    """这个标签（先过别名）下最近的 MAX_TAG_ITEMS 篇，新的在前；返回（条目，这个标签下一共几篇）。
    条目取自 tags.items_for（path 相对 Spark/）；再按「Spark/」+ path 到 build_index 的 by_path 里找处理记录，
    找到的（节目、演讲、信息文章）补上小结正文；剪藏、论文没有处理记录，只用 tags 给的一句话。"""
    hits = tags.items_for(tag, root or vault.vault_root())
    out = []
    for h in hits[:MAX_TAG_ITEMS]:
        row = index["items"].get(index["by_path"].get(f"{vault.SPARK_DIRNAME}/{h['path']}")) or {}
        date = h["date"].replace("-", "") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", h["date"] or "") else ""
        body = row.get("body", "")
        if h["type"] in ("clip", "paper"):   # 没有处理记录：取文件里「## 摘要」一节（同 picked_items 的正则，去图片），读不到就只用 tldr
            try:
                with open(os.path.join(root or vault.vault_root(), vault.SPARK_DIRNAME, *h["path"].split("/")), encoding="utf-8") as f:
                    m = re.search(r"\n## 摘要\n(.*?)(?=\n## |\Z)", f.read(), re.S)
                body = _strip_images(m.group(1)) if m else ""
            except OSError:
                body = ""
        out.append({"type": TAG_TYPE_LABELS.get(h["type"], h["type"]), "show": h["source"], "title": h["title"], "date": date,
                    "tldr": h["summary"] or row.get("tldr", ""), "body": body})
    return out, len(hits)


def tag_prompt(tag: str, items: list[dict], total: int) -> str:
    blocks = []
    for i, it in enumerate(items, 1):
        part = [f"[{i}] {it['type']}　{_source(it)}"]
        if it["tldr"]:
            part.append(f"一句话：{it['tldr']}")
        if _cut(it["body"], 1000):
            part.append(_cut(it["body"], 1000))
        blocks.append("\n".join(part))
    cut = total > len(items)
    lead = f"第二行单独写一句：「{tag_limit_note(total)}。」然后再写这几节：" if cut else "从第二行开始写这几节："
    head = tag_limit_note(total) if cut else f"共 {len(items)} 篇"
    return f"""下面是我笔记库里带着「{tag}」这个标签的内容，按日期从新到旧排列。请把它们放在一起，写一份主题综述。

{tag_title_rule(tag)}
{lead}
## 这些内容合起来在讲什么
两三段，说清这批内容围绕的是什么问题、各自从什么角度谈。
## 互相印证的观点
几条，每条一两句，写明哪几篇都支持这个看法，注明出处。
## 互相矛盾或有分歧的地方
各方在哪些问题上说法不同，各自的依据是什么，注明出处。材料里没有分歧就写「没有」，不要硬凑。
## 值得接着追问的问题
两三个，每个一句话。

{_STYLE}

===== 材料（{head}）=====
{chr(10).join(chr(10) + b for b in blocks)}
"""


# ---------------------------------------------------------------- 观点检验

CLAIMS_EXTRACT_PROMPT = """下面是我笔记库里较早的一批节目和文章的小结。请从中摘出嘉宾或作者对未来的判断和预测：
有明确指向、过一段时间能检验的（比如「X 会在两年内发生」「Y 路线会胜出」「Z 公司会如何」），不要泛泛的观点和事实陈述。

每条输出一行 JSON，字段：
{{"claim": "判断内容（一句话，保留原意）", "who": "谁说的", "source": 材料编号（数字）, "horizon": "说的时间范围，没说就写空串"}}
只输出 JSON 行，不要别的文字。最多 {limit} 条，挑最具体、最有分量的。
{topic_line}
===== 材料 =====
{material}
"""


def _extract_claims(old: list[dict], topic: str, limit: int = 30) -> list[dict]:
    blocks = "\n\n".join(f"[{i}] {_source(it)}\n{_cut(it['body'] or it['tldr'], 1500)}" for i, it in enumerate(old, 1))
    raw = _llm(CLAIMS_EXTRACT_PROMPT.format(
        limit=limit, material=blocks,
        topic_line=f"只摘跟「{topic}」有关的。\n" if topic else ""), max_tokens=6000)
    claims = []
    for line in raw.splitlines():
        line = line.strip().strip(",")
        if not line.startswith("{"):
            continue
        try:
            c = json.loads(line)
        except ValueError:
            continue
        try:
            src = old[int(c.get("source")) - 1]
        except (TypeError, ValueError, IndexError):
            continue
        if c.get("claim"):
            claims.append({"claim": str(c["claim"]), "who": str(c.get("who") or ""), "horizon": str(c.get("horizon") or ""),
                           "source": src})
    return claims[:limit]


def claims_prompt(claims: list[dict], new: list[dict], topic: str) -> str:
    cl = "\n".join(f"[C{i}] {c['claim']}（{c['who'] or '说话人不详'}，{_source(c['source'])}"
                   f"{'，时间范围：' + c['horizon'] if c['horizon'] else ''}）" for i, c in enumerate(claims, 1))
    ev = "\n\n".join(f"[E{i}] {_source(it)}\n{it['tldr']}\n{_cut(it['body'], 700)}" for i, it in enumerate(new, 1))
    return f"""下面左边是较早时候嘉宾和作者做出的判断与预测，右边是之后进来的节目和文章的小结。{f'主题是「{topic}」。' if topic else ''}
请逐条检验这些判断。

请写这几节：
## 检验结果
一个 Markdown 表格，列：判断（含谁说的、出处）｜结论｜依据。结论只能是：应验、部分应验、被推翻、尚无定论。
依据写清楚是后来哪篇材料（出处）说了什么；后来的材料里没提到的就写「尚无定论」，不要凭常识判断。
## 几点观察
谁的判断更靠谱、哪类预测容易落空、有没有大家都没料到的变化。三到五条。

{_STYLE}

===== 较早的判断（共 {len(claims)} 条）=====
{cl}

===== 之后进来的材料（共 {len(new)} 篇）=====
{ev or '（这段时间之后没有相关的新材料）'}
"""


# ---------------------------------------------------------------- 剪藏复盘

def reading_notes(text: str, max_marks: int = 12) -> str:
    """一篇里我自己留下的：读后感、划线、批注，拼成给模型看的几行，没有就是空串（写法见 core/annotations.py）。"""
    return annotations.prompt_lines(text, max_marks)


def clip_items(root: str) -> list[dict]:
    """剪藏的每一篇：文件头 + 摘要（没有摘要就取正文开头）。"""
    out = []
    folder = os.path.join(root, *clips.CLIPS_DIR.split("/"))
    for c in clips.load_clips(root):
        try:
            with open(os.path.join(folder, c["name"]), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        if annotations.is_stub(text):
            continue   # 占位剪藏（存了链接、正文还没抓到）：没有内容可复盘
        fm = clips.frontmatter(text)
        m = re.search(r"\n## 摘要\n(.*?)(?=\n## |\Z)", text, re.S) or re.search(r"\n## 正文\n(.*)", text, re.S)
        excerpt = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", m.group(1) if m else "")
        out.append(dict(c, note=str(fm.get("note") or ""), excerpt=_cut(excerpt, 600), mine=reading_notes(text)))
    return out


def clips_prompt(period: str, items: list[dict], earlier_tags: list[tuple[str, int]], related: list[dict]) -> str:
    blocks = []
    for i, c in enumerate(items, 1):
        part = [f"[{i}] 《{c['title']}》（{c['source'] or '来源不详'}，{c['clipped']} 存）"]
        if c["tags"]:
            part.append("标签：" + "、".join(c["tags"]))
        if c["note"]:
            part.append(f"我存它时的备注：{c['note']}")
        if c.get("mine"):
            part.append(c["mine"])
        if c["excerpt"]:
            part.append(c["excerpt"])
        blocks.append("\n".join(part))
    earlier = "、".join(f"{t}（{n} 篇）" for t, n in earlier_tags[:30]) or "（这段时间以前没有剪藏，或者都没打标签）"
    rel = "\n".join(f"- {_source(it)}：{it['tldr'] or '（没有一句话总结）'}" for it in related)
    return f"""你在帮我做一次剪藏复盘，时间范围是{period}。剪藏是我在手机上看到觉得值得留下、主动存下来的文章，最能说明我这段时间在关注什么。有些篇后面带着「我的读后感」「我的划线和批注」，那是我读完自己留下的，比摘要更能说明我看重什么。

{CLIPS_TITLE_RULE}
从第二行开始写这几节：
## 这段时间在关注什么
把这些剪藏按话题归成 3 到 6 组（不按来源），每组一两句话说清我在追的是什么问题，列出对应的篇目。
## 各个话题的要点
每个话题挑最有分量的几条事实或观点，每条一两句，注明出处。先用我自己留下的：写了读后感的以读后感为准，其次是我划的线和批注，再其次是备注；这些都没有的才从摘要里挑。
## 关注点的变化
跟这段时间以前的剪藏（下面给了以前各标签的篇数）比，哪些是新冒出来的关注点，哪些在持续，哪些淡了。以前没有剪藏就写「这是第一次剪藏复盘，还没有可比的」。
## 值得接着看的
从「笔记库里相关的内容」里挑 3 到 6 篇跟这些话题最相关的，说明为什么值得看。列表为空就写「笔记库里暂时没有相关的新内容」。
## 可以继续追的问题
3 到 5 个值得接着跟的问题，每个一句话，写成以后能用来检索或订阅的样子。

{_STYLE}

===== 这段时间的剪藏（共 {len(items)} 篇）=====
{chr(10).join(chr(10) + b for b in blocks).strip()}

===== 这段时间以前的剪藏，各标签的篇数 =====
{earlier}

===== 笔记库里相关的内容（这段时间进来的，按标签匹配，共 {len(related)} 篇）=====
{rel or '（无）'}
"""


# ---------------------------------------------------------------- 剪藏综合小结

def _strip_images(s: str) -> str:
    return re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)


def picked_items(root: str, paths: list[str]) -> list[dict]:
    """挑出来的几篇：剪藏取文件头、摘要和正文，别的笔记（节目小结、信息跟进、报告）取全文。去掉图片，
    正文按篇数平分字数；按时间先后排。"""
    each = max(1500, min(6000, PICKED_BUDGET // max(len(paths), 1)))
    by_name = {c["name"]: c for c in clips.load_clips(root)}
    folder = os.path.join(root, *clips.CLIPS_DIR.split("/"))
    out, seen = [], set()
    for p in paths:
        if p in seen or not clips.is_note_path(p):
            continue
        seen.add(p)
        c = by_name.get(p[len(clips.CLIPS_DIR) + 1:]) if clips.is_clip_path(p) else None
        try:
            with open(os.path.join(folder, c["name"]) if c else os.path.join(root, *p.split("/")), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        fm = clips.frontmatter(text)
        if c:
            m = re.search(r"\n## 摘要\n(.*?)(?=\n## |\Z)", text, re.S)
            b = re.search(r"\n## 正文\n(.*)", text, re.S)
            out.append(dict(c, note=str(fm.get("note") or ""), summary=_cut(_strip_images(m.group(1)) if m else "", 1200),
                            body=_cut(_strip_images(b.group(1)) if b else "", each), path=p, mine=reading_notes(text)))
            continue
        # 信息文章带译文的：只给原文（小结是中文的，译文跟原文重复，还占字数；同 apps/notes2insight/vault.read_note）
        body = re.sub(r"\A---\n.*?\n---\n", "", track_translate.original_only_if_article(p, text), flags=re.S)
        h = re.search(r"^# +(.+)$", body, re.M)
        name = os.path.basename(p)[:-3]
        d = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
        parts = p.split("/")
        rel = layout.spark_rel(p)
        # 节目、会议：节目名（新布局跳过 会议/ 播客/ 这一层）；剪藏、论文、信息等：第一层的名字，同原来
        source = (layout.show_label(rel) or parts[1]) if rel is not None and layout.layer_of(rel) in ("summit", "series", "legacy") \
            else parts[1] if parts[0] == vault.SPARK_DIRNAME else "报告"
        out.append({"name": name, "title": h.group(1).strip() if h else name, "source": source,
                    "clipped": f"{d[1]}-{d[2]}-{d[3]}" if d else "", "tags": [], "note": "", "summary": "",
                    "body": _cut(_strip_images(body), each), "path": p})
    return sorted(out, key=lambda c: (c["clipped"], c["name"]))


def picked_prompt(items: list[dict]) -> str:
    blocks = []
    for i, c in enumerate(items, 1):
        part = [f"[{i}] 《{c['title']}》（{c['source'] or '来源不详'}，{c['clipped'] or '日期不详'}）"]
        if c["tags"]:
            part.append("标签：" + "、".join(c["tags"]))
        if c["note"]:
            part.append(f"我存它时的备注：{c['note']}")
        if c.get("mine"):
            part.append(c["mine"])
        if c["summary"]:
            part.append(f"摘要：\n{c['summary']}")
        if c["body"]:
            part.append(f"正文：\n{c['body']}")
        blocks.append("\n".join(part))
    return f"""下面是我挑出来的 {len(items)} 篇内容，想放在一起看。请写一份综合小结。

第一行写：TITLE: <这份小结的标题，不超过 20 字，说清这组内容的主题，不要用某一篇的原标题，不要带书名号>
从第二行开始写这几节：
## 这几篇在讲什么
两三句话说清这组文章共同围绕的问题。如果其实是几个不相干的话题，就直说，并分组说明。
## 各篇要点
每篇一个小标题（用文章标题），下面两到四条要点。带着「我的读后感」「我的划线和批注」的，要点先从这些里出，再补正文里别的；我写了备注的，结合备注说。
## 共识和分歧
几篇之间说法一致的地方、互相矛盾或角度不同的地方，各自的依据是什么，注明出处。
## 放在一起看出来的
单看一篇看不出、合起来才明显的：互相印证的趋势、互补的信息、还缺哪一块。三到五条。
## 可以继续追的问题
3 到 5 个值得接着跟的问题，每个一句话。

{_STYLE}

===== 内容（共 {len(items)} 篇，按时间先后排）=====
{chr(10).join(chr(10) + b for b in blocks).strip()}
"""


def picked_title(first_title: str, count: int) -> str:
    t = first_title if len(first_title) <= 24 else first_title[:24] + "…"
    return f"剪藏综合小结：《{t}》等 {count} 篇"


def split_title(raw: str) -> tuple[str, str]:
    """模型第一行写的 TITLE: 标题拆出来，返回 (标题, 其余正文)。没写就返回空标题。"""
    m = re.match(r"\s*\**TITLE\**\s*[:：]\s*(.+?)\s*\n", raw + "\n", re.I)
    if not m:
        return "", raw
    return m.group(1).strip(" *《》\"「」")[:40], raw[m.end():]


# ---------------------------------------------------------------- 生成

def _notify(source: str, kind: str) -> None:
    """发「笔记库变了」（core/vault_events，只入队）。发不出去不影响保存。"""
    try:
        from core import vault_events
        vault_events.notify(source, kind)
    except Exception:  # noqa: BLE001
        pass


def _write(kind: str, title: str, meta: list[str], body: str, name: str, lead: str = "") -> str:
    """复盘（run）、讨论存成复盘（core/discuss.save）都从这里写：新的一篇发 new，同名覆盖发 edit。"""
    os.makedirs(out_dir(), exist_ok=True)
    path = os.path.join(out_dir(), name)
    text = f"# {title}\n\n" + "\n".join(f"- {m}" for m in meta) + "\n\n" + (lead + "\n\n" if lead else "") + body.strip() + "\n"
    existed = os.path.exists(path)
    atomic.write_text(path, text)
    _notify("review_save", "edit" if existed else "new")
    return path


def _safe(name: str) -> str:
    return re.sub(r"[\\/:*?\"<>|\s]+", "_", name).strip("_")[:40] or "未命名"


def _titled(title: str) -> str:
    """文件名里日期前面带上标题（「复盘_阅读_AI_安全与芯片出口_20261112-20261119.md」）。
    放在日期前面：书架按文件名里最后一个 8 位数字认日期，标题里的数字不能抢了它。"""
    return f"{_safe(title)}_" if title else ""


def run(kind: str, params: dict, progress: Progress = lambda s: None) -> str:
    """生成一份复盘，返回写出的文件路径。"""
    if kind not in KINDS or kind == "discuss":   # 讨论是一问一答攒出来再存的（core/discuss.py），不是生成出来的
        raise ReviewError(f"不认识的复盘类型：{kind}")
    root = vault.vault_root()
    progress("读笔记库的处理记录")
    index = build_index(root)
    now = time.time()
    today = time.strftime("%Y%m%d")
    stamp = zh_stamp()
    written = zh_date(datetime.now())

    if kind == "reading":
        days = int(params.get("days") or 7)
        if not 1 <= days <= 366:
            raise ReviewError("天数应该在 1 到 366 之间")
        note = _pull_phone_reads(progress)
        since = now - days * 86400
        mat = reading_material(index, since, now)
        if not mat["read_total"]:
            # 阅读复盘只写读过的：没读过就不写，别拿新进来的内容凑一篇
            raise ReviewError(f"近 {days} 天没有阅读记录（打开一篇停留 20 秒才算读过）")
        period = period_text(datetime.fromtimestamp(since), datetime.now(), days)
        progress("写阅读复盘")
        title, body = split_title(_llm(reading_prompt(mat, root, period)))
        meta = [f"生成时间：{stamp}"] + ([f"时间范围：{period}"] if title else []) + [f"读了 {mat['read_total']} 篇（电脑上 {mat['desktop']}，手机上 {mat['phone']}）；"
                f"这段时间新进来但没读的 {mat['unread_total']} 篇"]
        if note:
            meta.append(note)
        return _write(kind, f"阅读复盘：{title or period}", meta, body,
                      f"复盘_阅读_{_titled(title)}{time.strftime('%Y%m%d', time.localtime(since))}-{today}.md",
                      lead_reading(period, mat["read_total"], mat["unread_total"]))

    if kind == "picked":
        items = picked_items(root, [p for p in params.get("paths") or [] if isinstance(p, str)])
        if len(items) < 2:
            raise ReviewError(f"综合小结至少要选 2 篇笔记库里有的剪藏，现在只找到 {len(items)} 篇")
        if len(items) > MAX_PICKED:
            raise ReviewError(f"一次最多选 {MAX_PICKED} 篇")
        progress(f"用 {len(items)} 篇剪藏写综合小结")
        title, body = split_title(_llm(picked_prompt(items)))
        names = "、".join(f"《{c['title']}》" for c in items)
        sources = json.dumps([c["path"] for c in items], ensure_ascii=False)
        return _write(kind, f"综合小结：{title}" if title else picked_title(items[0]["title"], len(items)),
                      [f"生成时间：{stamp}", f"选了 {len(items)} 篇：{names}"], body + f"\n\n<!-- sources: {sources} -->",
                      f"复盘_综合_{_safe(title) if title else _safe(items[0]['title']) + f'等{len(items)}篇'}_{time.strftime('%Y%m%d%H%M')}.md",
                      lead_picked(len(items), written))

    if kind == "clips":
        days = int(params.get("days") or 30)
        if not 1 <= days <= 366:
            raise ReviewError("天数应该在 1 到 366 之间")
        since = now - days * 86400
        lo = time.strftime("%Y-%m-%d", time.localtime(since))
        lo_compact = lo.replace("-", "")
        every = clip_items(root)
        items = sorted((c for c in every if c["clipped"] >= lo), key=lambda c: c["clipped"])
        if not items:
            raise ReviewError(f"近 {days} 天没有剪藏")
        earlier: dict[str, int] = {}
        for c in every:
            if c["clipped"] < lo:
                for t in set(c["tags"]):
                    earlier[t] = earlier.get(t, 0) + 1
        tags = {t for c in items for t in c["tags"] if len(t) >= 2}
        related = sorted((it for it in index["items"].values()
                          if (it["date"] or it["updated_at"][:10].replace("-", "")) >= lo_compact
                          and any(t.lower() in (it["title"] + it["tldr"]).lower() for t in tags)),
                         key=lambda it: it["date"], reverse=True)[:MAX_RELATED_ITEMS]
        period = period_text(datetime.fromtimestamp(since), datetime.now(), days)
        progress(f"用 {len(items)} 篇剪藏写复盘")
        title, body = split_title(_llm(clips_prompt(period, items[-MAX_CLIP_ITEMS:],
                                                   sorted(earlier.items(), key=lambda kv: (-kv[1], kv[0])), related)))
        return _write(kind, f"剪藏复盘：{title or period}",
                      [f"生成时间：{stamp}"] + ([f"时间范围：{period}"] if title else []) + [f"这段时间存了 {len(items)} 篇，更早的 {len(every) - len(items)} 篇；"
                                            f"笔记库里相关的新内容 {len(related)} 篇"],
                      body, f"复盘_剪藏_{_titled(title)}{lo_compact}-{today}.md", lead_clips(period, len(items)))

    if kind == "tag":
        tag = str(params.get("tag") or "").strip()
        if not tag:
            raise ReviewError("主题综述要指定一个标签")
        items, total = tag_material(tag, index, root)
        if not items:
            raise ReviewError(f"标签「{tag}」下没有内容，不能写综述")
        progress(f"用 {len(items)} 篇写主题综述")
        title, body = split_title(_llm(tag_prompt(tag, items, total)))
        read = f"读了 {len(items)} 篇" + (f"（{tag_limit_note(total)}）" if total > len(items) else "")
        dates = [it["date"] for it in items if it["date"]]   # 材料自带的日期，不另外去扫
        return _write(kind, f"主题综述：{title or tag}", [f"生成时间：{stamp}", f"主题：{tag}", read],
                      body, f"复盘_主题综述_{_safe(tag)}_{today}.md",
                      lead_tag(tag, len(items), written, _zh_compact(min(dates, default="")), _zh_compact(max(dates, default=""))))

    topic = str(params.get("topic") or "").strip()
    if kind == "topic":
        if not topic:
            raise ReviewError("主题来龙去脉要填一个主题")
        cands = _search(topic, progress)
        items = _items_for_paths(index, [c["path"] for c in cands if (c.get("relevance") or 0) >= 2])[:MAX_TOPIC_ITEMS]
        if len(items) < 3:
            raise ReviewError(f"笔记库里跟「{topic}」相关、有处理记录的内容只有 {len(items)} 篇，不够复盘")
        progress(f"用 {len(items)} 篇写来龙去脉")
        title, body = split_title(_llm(topic_prompt(topic, items)))
        dates = sorted(it["date"] for it in items if it["date"])
        span = f"{_fmt_date(dates[0])} 到 {_fmt_date(dates[-1])}" if dates else "日期不详"
        return _write(kind, f"来龙去脉：{title}" if title else f"主题来龙去脉：{topic}",
                      [f"生成时间：{stamp}"] + ([f"检索的主题：{topic}"] if title else []) + [f"材料 {len(items)} 篇，时间跨度 {_zh_span(span)}"],
                      body, f"复盘_主题_{_safe(topic)}_{today}.md", lead_topic(topic, len(items), span, written))

    # claims
    months = int(params.get("months") or 6)
    if not 1 <= months <= 60:
        raise ReviewError("月数应该在 1 到 60 之间")
    cutoff = time.strftime("%Y%m%d", time.localtime(now - months * 30 * 86400))
    if topic:
        pool = _items_for_paths(index, [c["path"] for c in _search(topic, progress) if (c.get("relevance") or 0) >= 2])
    else:
        pool = list(index["items"].values())
    dated = [it for it in pool if it["date"] and it["body"]]
    old = sorted((it for it in dated if it["date"] < cutoff), key=lambda it: it["date"], reverse=True)[:MAX_OLD_ITEMS]
    new = sorted((it for it in dated if it["date"] >= cutoff), key=lambda it: it["date"], reverse=True)[:MAX_NEW_ITEMS]
    if not old:
        raise ReviewError(f"{months} 个月以前{'跟「' + topic + '」相关' if topic else ''}的内容一篇都没有，没有可检验的判断")
    progress(f"从 {len(old)} 篇较早的内容里摘判断")
    claims = _extract_claims(old, topic)
    if not claims:
        raise ReviewError("较早的内容里没有摘出能检验的判断或预测")
    progress(f"对照之后的 {len(new)} 篇检验 {len(claims)} 条判断")
    body = _llm(claims_prompt(claims, new, topic))
    title = f"观点检验：{topic}" if topic else f"观点检验：{months} 个月前的判断"
    return _write(kind, title, [f"生成时间：{stamp}",
                                f"判断取自 {_zh_compact(cutoff)} 以前的 {len(old)} 篇，对照之后的 {len(new)} 篇，共 {len(claims)} 条"],
                  body, f"复盘_观点检验_{_safe(topic) if topic else f'{months}个月'}_{today}.md",
                  lead_claims(topic, _zh_compact(cutoff), len(old), len(new), len(claims), written))


# ---------------------------------------------------------------- 继续追问（同手机 ReviewRunner.followUp）

FOLLOWUP_PROMPT = """下面是我之前写的一份小结{with_material}。请根据这些内容回答我的问题。材料里没有的就说没有，不要编。不要开场白和收尾总结，用平实的中文。

我的问题：{question}

===== 小结 =====
{doc}
{material}
"""
MAX_QUESTION_CHARS = 500


def followup_prompt(doc: str, question: str, root: str = "") -> str:
    """当初选的文章记在文件末尾的 sources 注释里，取出来一起给模型（剪藏综合小结才有）。"""
    material = ""
    m = re.search(r"<!-- sources: (\[.*?\]) -->", doc)
    if m:
        try:
            paths = [p for p in json.loads(m.group(1)) if isinstance(p, str)]
        except ValueError:
            paths = []
        items = picked_items(root or vault.vault_root(), paths)
        material = "\n\n".join(f"《{c['title']}》\n{c['summary']}\n{c['body']}" for c in items)
    return FOLLOWUP_PROMPT.format(with_material="和它用到的原文" if material else "", question=question,
                                  doc=_cut(doc, 20000), material=f"\n===== 原文 =====\n{material}" if material else "")


def with_followup(text: str, question: str, answer: str) -> str:
    """答案接在复盘末尾（sources 注释前面），以后打开还在（同手机 DocEdit.withFollowUp）。"""
    piece = f"## 追问：{question}\n\n{answer.strip()}\n\n"
    i = text.find("<!-- sources:")
    if i >= 0:
        return text[:i] + piece + text[i:]
    return text.strip("\n") + "\n\n" + piece


def is_review_path(rel: str) -> bool:
    """复盘（相对库根）：老布局 output/复盘/ 下、新布局 Spark/报告/复盘/ 下的 .md（core/output_layout，两种都认）。"""
    from core import output_layout
    if not (output_layout.report_kind(rel) == "review" and rel.endswith(".md") and ".." not in rel.split("/")):
        return False
    # 新布局的复盘路径，只在笔记库迁移过（有标记）时收
    return not rel.startswith(output_layout.REPORTS_REL + "/") or output_layout.is_new_layout(vault.vault_root())


def followup(rel: str, question: str) -> str:
    """问一个问题，答案写进这份复盘。返回写好的文件路径。"""
    question = question.strip()
    if not question or len(question) > MAX_QUESTION_CHARS:
        raise ReviewError("问题不能是空的，也不能太长")
    if not is_review_path(rel):
        raise ReviewError("只有复盘能继续追问")
    root = vault.vault_root()
    path = os.path.join(root, *rel.split("/"))
    with open(path, encoding="utf-8") as f:
        text = f.read()
    answer = _llm(followup_prompt(text, question, root), max_tokens=4000)
    with open(path, encoding="utf-8") as f:
        latest = f.read()   # 模型回答期间文件可能被改过（比如划了重点），在最新的内容上接
    atomic.write_text(path, with_followup(latest, question, answer))
    _notify("review_followup", "edit")
    return path
