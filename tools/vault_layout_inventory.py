"""
笔记库分层搬家的只读清点（方案见 docs/笔记库分层方案.md）。不写、不挪、不改任何文件，也不连服务。

    python3 tools/vault_layout_inventory.py [--vault <笔记库根目录>] [--spark-home <~/.spark>] [--json]

算出来的东西：
- 新旧路径对照：Spark/ 下每个节目文件夹按处理记录（.manifest.json）的 content_type 分到 会议/（summit；
  缺 content_type 但有 event_dates 的也算）或 播客/（其余）；顺带改名（RENAMES）；「信息跟进」改名「信息」；
  TRASH 里的进废纸篓（先核对它的每一条在 DUPLICATE_OF 里都有，按条目 id 或原文链接认）。
- 会撞的地方：新路径已经有东西；节目主页（<文件夹>/<文件夹>.md）的文件名跟别处同名（Obsidian 的 [[名字]] 会认错）。
- 订阅（<spark-home>/subscriptions.json）里 folder 要改的条数。
- 指向搬走文件夹的链接：相对写法的 Markdown 链接（分文件夹里面、跨文件夹两种）、带路径的 [[...]]、
  文字里出现的 Spark/<旧名>/、指向改名主页的 [[旧名]]。
- 按路径记着的索引：Spark/.tags.json（docs、sources）、Spark/.related.json、阅读记录、待处理会议、
  数据线暂存（cable-staging）里留着的旧文件夹。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from collections import Counter
from typing import Optional

FIXED_KEEP = ("剪藏", "论文", "笔记")          # 不动
TRACK_OLD, TRACK_NEW = "信息跟进", "信息"
SUMMIT_DIR, SERIES_DIR = "会议", "播客"
RENAMES = {
    "a16z - Videos": "a16z Podcast",   # 去掉「 - Videos」后跟 信息/a16z 重名，按播客加「 Podcast」
    "SemiAnalysis - Videos": "SemiAnalysis",
    "硅谷101 - Videos": "硅谷101",
    "YC Starup School": "YC Startup School",
    "YC Starup School 2026": "YC Startup School 2026",
}
TRASH = ("a16z",)                               # 进废纸篓
DUPLICATE_OF = {"a16z": f"{TRACK_OLD}/a16z"}    # 进废纸篓前核对：每一条在这里都有
LINK_EXTS = (".md", ".canvas", ".base", ".html")
_MDLINK = re.compile(r"\]\(<?([^)>\s]+)>?\)")
_WIKI = re.compile(r"\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]")


def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _rows(manifest: dict) -> dict:
    e = manifest.get("entries") or {}
    return dict(e) if isinstance(e, list) else e


def kind_of(manifest: dict) -> str:
    """summit 还是 series：content_type 说了算；没写的，有 event_dates 算会议，别的算节目。"""
    ct = manifest.get("content_type")
    if ct in ("summit", "series"):
        return ct
    return "summit" if manifest.get("event_dates") else "series"


def build_map(spark_dir: str) -> dict:
    """{"moves": [{from, to, kind}], "trash": [...], "problems": [...], "notes": [...]}，路径都相对 Spark/。"""
    moves, trash, problems, notes = [], [], [], []
    names = sorted(n for n in os.listdir(spark_dir)
                   if not n.startswith(".") and os.path.isdir(os.path.join(spark_dir, n)))
    for n in names:
        if n in FIXED_KEEP or n in (SUMMIT_DIR, SERIES_DIR, TRACK_NEW):
            continue
        if n == TRACK_OLD:
            moves.append({"from": n, "to": TRACK_NEW, "kind": "track"})
            continue
        man_path = os.path.join(spark_dir, n, ".manifest.json")
        man = _load_json(man_path, None)
        if not isinstance(man, dict):
            problems.append(f"{n}：没有能读的 .manifest.json，不知道放进会议还是播客")
            continue
        if n in TRASH:
            trash.append(n)
            continue
        kind = kind_of(man)
        parent = SUMMIT_DIR if kind == "summit" else SERIES_DIR
        if not man.get("content_type"):
            notes.append(f"{n}：处理记录没写 content_type，按 {'有' if kind == 'summit' else '没有'} event_dates 算{parent}")
        moves.append({"from": n, "to": f"{parent}/{RENAMES.get(n, n)}", "kind": kind})
    targets = Counter(m["to"] for m in moves)
    for m in moves:
        if targets[m["to"]] > 1:
            problems.append(f"撞名：好几个文件夹都要搬到 {m['to']}")
        if os.path.exists(os.path.join(spark_dir, m["to"])):
            problems.append(f"撞名：{m['to']} 已经有了")
    for t in trash:
        if any(m["to"].split("/")[-1] == t and m["from"] != t for m in moves):
            notes.append(f"{t} 要先进废纸篓，再把别的文件夹改名成 {t}")
    return {"moves": moves, "trash": trash, "problems": problems, "notes": notes}


def overview_collisions(spark_dir: str, plan: dict) -> list[str]:
    """搬完以后节目主页 <文件夹>/<文件夹>.md 的文件名跟信息订阅的主页同名：[[名字]] 会有两个去处。"""
    out = []
    track = os.path.join(spark_dir, TRACK_OLD)
    track_homes = set()
    if os.path.isdir(track):
        for sub in os.listdir(track):
            if os.path.isfile(os.path.join(track, sub, sub + ".md")):
                track_homes.add(sub)
    for m in plan["moves"]:
        if m["kind"] == "track":
            continue
        new = m["to"].split("/")[-1]
        if new in track_homes:
            out.append(f"{m['to']}/{new}.md 跟 {TRACK_NEW}/{new}/{new}.md 同名")
    return out


def check_duplicates(spark_dir: str) -> list[dict]:
    """TRASH 里每个文件夹的条目在 DUPLICATE_OF 里有没有（按条目 id 或原文链接）。"""
    out = []
    for t in TRASH:
        src = _load_json(os.path.join(spark_dir, t, ".manifest.json"), None)
        other = _load_json(os.path.join(spark_dir, DUPLICATE_OF.get(t, ""), ".manifest.json"), None)
        if not isinstance(src, dict):
            continue
        rows_a = _rows(src)
        rows_b = _rows(other) if isinstance(other, dict) else {}
        urls = {(r.get("entry") or {}).get("url") for r in rows_b.values()}
        missing = [k for k, r in rows_a.items()
                   if k not in rows_b and (r.get("entry") or {}).get("url") not in urls]
        out.append({"folder": t, "duplicate_of": DUPLICATE_OF.get(t), "rows": len(rows_a), "missing": missing})
    return out


def scan_subscriptions(subs_path: str, spark_dir: str, plan: dict) -> dict:
    subs = _load_json(subs_path, [])
    by_from = {m["from"]: m["to"] for m in plan["moves"]}
    changes, kinds = [], Counter()
    for it in subs if isinstance(subs, list) else []:
        folder = it.get("folder") or ""
        rel = os.path.relpath(folder, spark_dir) if folder else ""
        top = rel.split(os.sep)[0]
        if rel.startswith("..") or top not in by_from:
            continue
        rest = rel.split(os.sep)[1:]
        changes.append({"id": it.get("id"), "name": it.get("name"), "kind": it.get("kind"),
                        "from": rel, "to": "/".join([by_from[top], *rest]),
                        "exists": os.path.isdir(folder)})
        kinds[it.get("kind")] += 1
    return {"total": len(subs) if isinstance(subs, list) else 0, "changes": changes, "by_kind": dict(kinds)}


def scan_links(vault_root: str, spark_dir: str, plan: dict) -> dict:
    olds = {m["from"]: m for m in plan["moves"]}
    olds.update({t: None for t in plan["trash"]})
    renamed_homes = {m["from"] for m in plan["moves"] if m["kind"] != "track" and m["to"].split("/")[-1] != m["from"]}
    alt = "|".join(re.escape(o) for o in sorted(olds, key=len, reverse=True))
    text_pat = re.compile(r"Spark/(" + alt + r")(?=[/\])|#\"'<\s]|$)") if alt else None
    c: Counter = Counter()
    files: Counter = Counter()
    examples: dict[str, list] = {}

    def ex(kind: str, rel: str, s: str) -> None:
        examples.setdefault(kind, [])
        if len(examples[kind]) < 3:
            examples[kind].append(f"{rel}：{s[:100]}")

    for dp, dns, fns in os.walk(vault_root):
        dns[:] = [d for d in dns if not d.startswith(".")]
        for fn in fns:
            if not fn.endswith(LINK_EXTS):
                continue
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, vault_root).replace(os.sep, "/")
            try:
                with open(full, encoding="utf-8") as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            own = rel.split("/")[1] if rel.startswith("Spark/") and rel.count("/") >= 2 else None
            hit = False
            if fn.endswith(".md"):
                for u in _MDLINK.findall(text):
                    if re.match(r"^[a-z][a-z0-9+.-]*:", u):
                        continue
                    target = os.path.normpath(os.path.join(dp, urllib.parse.unquote(u.split("#")[0])))
                    r = os.path.relpath(target, spark_dir).replace(os.sep, "/")
                    top = r.split("/")[0]
                    if r.startswith("..") or top not in olds:
                        continue
                    kind = "md_inside" if own == top else "md_cross"
                    c[kind] += 1
                    hit = True
                    if kind == "md_cross":
                        ex(kind, rel, u)
                for w in _WIKI.findall(text):
                    w = w.strip()
                    if "/" in w:
                        p = w[len("Spark/"):] if w.startswith("Spark/") else w
                        if p.split("/")[0] in olds:
                            c["wiki_path"] += 1
                            hit = True
                            ex("wiki_path", rel, w)
                    elif w.removesuffix(".md") in renamed_homes:
                        c["wiki_renamed_home"] += 1
                        hit = True
            if text_pat:
                n = len(text_pat.findall(text))
                if n:
                    c["text_spark_path"] += n
                    hit = True
                    m = text_pat.search(text)
                    ex("text_spark_path", rel, text[max(0, m.start() - 20):m.end() + 40].replace("\n", " "))
            if hit:
                area = rel.split("/")[0]
                if area == "Spark" and own:
                    area = "Spark/" + (own if own in (TRACK_OLD, *FIXED_KEEP) else "<节目>")
                files[area] += 1
    return {"counts": dict(c), "files": dict(files), "examples": examples}


def scan_indexes(spark_dir: str, spark_home: str, plan: dict) -> dict:
    olds = {m["from"] for m in plan["moves"]} | set(plan["trash"])

    def moved(rel: str) -> bool:
        return isinstance(rel, str) and rel.split("/")[0] in olds

    out: dict = {}
    tags = _load_json(os.path.join(spark_dir, ".tags.json"), {})
    for sect in ("docs", "sources"):
        d = tags.get(sect) if isinstance(tags, dict) else None
        if isinstance(d, dict):
            out[f".tags.json {sect}"] = [sum(moved(k) for k in d), len(d)]
    rel = _load_json(os.path.join(spark_dir, ".related.json"), {})
    docs = rel.get("docs") if isinstance(rel, dict) else None
    if isinstance(docs, dict):
        out[".related.json docs"] = [sum(moved(k) for k in docs), len(docs)]
    n = m = 0
    try:
        with open(os.path.join(spark_home, "reading-log.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                n += 1
                p = e.get("path") or e.get("show") or ""
                if isinstance(p, str) and p.startswith("Spark/") and moved(p[len("Spark/"):]):
                    m += 1
    except OSError:
        pass
    out["reading-log.jsonl"] = [m, n]
    pend = _load_json(os.path.join(spark_home, "state", "pending_meetings.json"), {})
    if isinstance(pend, dict):
        hits = 0
        for v in pend.values():
            p = (v or {}).get("path") or ""
            r = os.path.relpath(p, spark_dir) if p else ".."
            hits += (not r.startswith("..")) and moved(r.split(os.sep)[0])
        out["state/pending_meetings.json"] = [hits, len(pend)]
    staging = os.path.join(spark_home, "cable-staging", "vault", "Spark")
    if os.path.isdir(staging):
        live = set(os.listdir(spark_dir))
        out["cable-staging 里多出来的文件夹"] = sorted(set(os.listdir(staging)) - live)
    return out


def inventory(vault_root: str, spark_home: str) -> dict:
    spark_dir = os.path.join(vault_root, "Spark")
    plan = build_map(spark_dir)
    plan["collisions"] = overview_collisions(spark_dir, plan)
    plan["duplicates"] = check_duplicates(spark_dir)
    plan["root_files"] = sorted(f for f in os.listdir(spark_dir) if os.path.isfile(os.path.join(spark_dir, f)))
    plan["subscriptions"] = scan_subscriptions(os.path.join(spark_home, "subscriptions.json"), spark_dir, plan)
    plan["links"] = scan_links(vault_root, spark_dir, plan)
    plan["indexes"] = scan_indexes(spark_dir, spark_home, plan)
    return plan


def format_inventory(inv: dict) -> str:
    lines = ["新旧路径（相对 Spark/）："]
    for m in inv["moves"]:
        lines.append(f"  {m['from']} → {m['to']}")
    for t in inv["trash"]:
        lines.append(f"  {t} → 废纸篓")
    by = Counter(m["to"].split("/")[0] for m in inv["moves"])
    lines.append(f"合计：会议 {by.get(SUMMIT_DIR, 0)}，播客 {by.get(SERIES_DIR, 0)}，"
                 f"改名 {sum(1 for m in inv['moves'] if m['to'].split('/')[-1] != m['from'])}，废纸篓 {len(inv['trash'])}")
    for d in inv["duplicates"]:
        lines.append(f"废纸篓核对：{d['folder']} 共 {d['rows']} 条，{d['duplicate_of']} 里没有的 {len(d['missing'])} 条"
                     + (f"：{'、'.join(d['missing'])}" if d["missing"] else ""))
    for k in ("problems", "collisions", "notes"):
        for s in inv[k]:
            lines.append(f"{ {'problems': '不能动手', 'collisions': '同名主页', 'notes': '注意'}[k] }：{s}")
    lines.append(f"Spark/ 根目录的文件：{'、'.join(inv['root_files']) or '没有'}")
    s = inv["subscriptions"]
    lines.append(f"订阅：共 {s['total']} 条，folder 要改 {len(s['changes'])} 条 {s['by_kind']}，"
                 f"其中文件夹已在磁盘上的 {sum(c['exists'] for c in s['changes'])} 条")
    lk = inv["links"]
    lines.append(f"链接：{lk['counts']}；涉及文件 {lk['files']}")
    for k, v in lk["examples"].items():
        for e in v:
            lines.append(f"  例 {k}：{e}")
    for k, v in inv["indexes"].items():
        lines.append(f"{k}：{v if not isinstance(v, list) or len(v) != 2 or not isinstance(v[0], int) else f'{v[0]}/{v[1]} 条要改'}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--vault", default="", help="笔记库根目录（默认按 Spark 设置）")
    ap.add_argument("--spark-home", default="", help="Spark 数据目录（默认 ~/.spark 或 SPARK_HOME）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    vault_root, spark_home = a.vault, a.spark_home
    if not vault_root or not spark_home:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        from core import paths, vault
        vault_root = vault_root or vault.vault_root()
        spark_home = spark_home or paths.spark_home()
    inv = inventory(os.path.expanduser(vault_root), os.path.expanduser(spark_home))
    print(json.dumps(inv, ensure_ascii=False, indent=1) if a.json else format_inventory(inv))
    return 1 if inv["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
