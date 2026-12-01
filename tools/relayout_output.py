"""
报告搬家：output/ → Spark/报告/（一次性工具，方案见 docs/output目录整理方案.md §1、§3、§4、§5 第 6 批）。
默认只出计划，加 --apply 才动手。

    python3 tools/relayout_output.py [--vault <笔记库根目录>] [--apply] [--json] [--verify]
        [--no-server-check] [--trash-dir <试跑用>] [--skip-search-index] [--undo <snapshot 文件夹>]

新旧路径（§1.2、§1.3，文件名一律不改）：
- output/ 第一层的单文件报告 → Spark/报告/洞察分析/<原名>。
- 多文件报告（GROUPS 里确认过的 10 组）→ Spark/报告/洞察分析/<YYYYMMDD 主题>/<原名>。
  第 10 组是 output/Scale Across Discussion at 2026 OCP Summit/ 整个文件夹改名。
- output/复盘/ → Spark/报告/复盘/（整个文件夹）。
- Spark/信息/简报/ → Spark/报告/简报/（整个文件夹，含 .cache/），里面的 ../<订阅>/x.md 改成 ../../信息/<订阅>/x.md。
- output/.organization-backups/ → macOS 废纸篓。
- output/.cleanup.json 复制一份到 Spark/报告/.cleanup.json（过渡期旧位置也留着，§1.3、§4.3）。
- 本来就断的链接（../index.md 这类）不碰；代码块、行内代码里的链接不改。

不能动手（blocker）：新位置已经有东西；旧、新位置都不在；output/ 里有不认识的文件夹；
有同名的多文件报告不在 GROUPS 里；Spark/报告/.layout 已经在、但还有没搬的。
Spark 服务（127.0.0.1:8760）必须停着（--apply、--undo 时问；只有连不上才放行，同 relayout_vault）。
任务队列必须是空的（迁移前排进去、迁移后才跑的任务会写 output/…，把旧文件夹建回来）：
数据线 TaskBook（SPARK_HOME/cable-tasks.json）有 waiting、running 的算 blocker；手机任务在 GitHub Issue 里，
服务关着时读不到，--apply 要用户加 --confirm-phone-tasks-empty 确认过才动手。
迁移后旧位置的 .cleanup.json 可能把 output/ 建回来（只装着它）：verify、重跑计划只看 output/ 里不是点开头的东西。

--apply（在笔记库同步锁里做，每一步先记撤回记录；中途出错倒着撤回，先删标记）：
 1. .organization-backups 进废纸篓。 2. 建 Spark/报告/、洞察分析/、10 个文件夹。 3. 逐个 os.rename。
 4. 复制 .cleanup.json。 5. 改链接（简报的相对链接；全库指向搬走文件的链接）。
 6. 剪藏、论文的 .edits.json、.renames.json 改键（有的话）。 7. Spark/.tags.json、Spark/.related.json 改键。
 8. 别名表 SPARK_HOME/state/vault-moves.json 和 Spark/.moves.json：在原来的表上加 files、prefixes、
    rewritten（这次改过内容的文件），原来 rewritten 里在 output/ 下的键换新路径。
 9. 最后写标记 Spark/报告/.layout（core/output_layout.marker_path、marker_content）。标记在 = 新布局生效。
 收尾（锁外，出错不撤回，重跑会补做）：全文索引刷新一次；数据线暂存删空文件夹。
 阅读记录不改（读时按别名表换）；取名对照表不碰；不调模型。

撤回记录：SPARK_HOME/migrate-snapshots/output-relayout-<时间>/（格式同 relayout_vault）。
断电、强行停下以后重跑 --apply：按上一次存下的对照表接着做。
--undo <snapshot>：先删标记，再按 journal 倒着撤回；搬家后又改过的文件不动，列出来交给人处理。
--verify：只读核对（标记、output/ 剩什么、每条搬了没有、简报链接都能打开、别名表）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.parse
import uuid
from collections import Counter
from contextlib import ExitStack
from typing import Callable, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core import layout, output_layout as ol, paths, vault, vault_moves  # noqa: E402
from tools import merge_show_folders as msf  # noqa: E402
from tools import relayout_vault as rv  # noqa: E402

SPARK = vault.SPARK_DIRNAME
OUTPUT = ol.LEGACY_REPORTS_DIRNAME
NEW_ROOT = ol.REPORTS_REL                                   # Spark/报告
INSIGHT = f"{NEW_ROOT}/{ol.INSIGHT_DIR}"                    # Spark/报告/洞察分析
BRIEF_NEW = f"{NEW_ROOT}/{ol.BRIEF_DIR}"                    # Spark/报告/简报
REVIEW_OLD, REVIEW_NEW = f"{OUTPUT}/{ol.REVIEW_DIR}", f"{NEW_ROOT}/{ol.REVIEW_DIR}"
BACKUPS = ".organization-backups"
CLEANUP = ".cleanup.json"
CABLE_TASKS = "cable-tasks.json"   # 数据线 TaskBook（core/cable_sync.TaskBook）存在 SPARK_HOME 下的文件
SNAP_PREFIX = "output-relayout-"   # 不能以 relayout- 开头：relayout_vault.find_resumable 会把它当成自己的
LINK_EXTS = rv.LINK_EXTS
REPORT_EXTS = (".deck.assets", ".deck.html", ".md", ".pptx")   # 同一份报告的几个文件（按名字去掉这些后配对）
SCALE_ACROSS = "Scale Across Discussion at 2026 OCP Summit"

# §1.2 确认过的 10 个文件夹：文件夹名 → 文件名去掉扩展名（REPORT_EXTS）后的写法。第 10 组整个文件夹改名。
GROUPS: dict = {
    "20260904 计算终端AI通信趋势": ["综述_计算终端AI通信趋势_20260904"],
    "20260905 长时程AI与RSI等四个方向": ["综述_长时程AI与RSI等四个方向_20260905"],
    "20260913 RSI从叙事走向工程实践": ["技术洞察报告_RSI从叙事走向工程实践_20260913"],
    "20260913 分阶段发布与截断验证": ["技术洞察报告_分阶段发布与截断验证_20260913"],
    "20260916 数据中心供电": ["技术洞察报告_数据中心供电_20260916", "欧洲对照_数据中心供电_20260916",
                          "CTO简报_欧洲数据中心供电_20260916"],
    "20260917 从算力囤积到RL扩展法则": ["技术洞察报告_从算力囤积到RL扩展法则_20260917"],
    "20260918 AI智能体长时程运行的工程约束": ["技术洞察报告_AI智能体长时程运行的工程约束_20260918"],
    "20261015 RSI已走到哪一步": ["技术洞察报告_RSI已走到哪一步_20261015"],
    "20261015 具身智能对芯片的需求画像": ["技术洞察报告_具身智能对芯片的需求画像_20261015"],
}
SCALE_GROUP = "20261018 跨园区AI训练的scale across工程路线"

FAIL_HOOK: Optional[Callable[[str], None]] = None   # 测试用：每一步做完调一次，抛错就模拟中途出错

RelayoutError = rv.RelayoutError
_Crash = rv._Crash
_sha, _read_bytes, _load_json, _dumps, _now, _nfc = rv._sha, rv._read_bytes, rv._load_json, rv._dumps, rv._now, rv._nfc


def _checkpoint(step: str) -> None:
    if FAIL_HOOK is not None:
        FAIL_HOOK(step)


def _abs(vault_root: str, rel: str) -> str:
    return os.path.join(vault_root, *rel.split("/"))


def _stem(name: str) -> str:
    for ext in REPORT_EXTS:
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def brief_old_rel(spark_dir: str) -> str:
    return f"{SPARK}/{layout.track_dirname(spark_dir)}/{layout.BRIEF_DIRNAME}"


def marker_path(vault_root: str) -> str:
    """标记文件 Spark/报告/.layout（core/output_layout.marker_path）。"""
    return ol.marker_path(vault_root)


def marker_bytes() -> bytes:
    return json.dumps(ol.marker_content(), ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------- 任务队列

PHONE_CONFIRM_FLAG = "--confirm-phone-tasks-empty"
PHONE_HINT = ("手机任务（GitHub Issue 里带 spark-task 标签、还没关的）在服务关着时读不到。"
              "请在手机的任务页或 GitHub 上确认没有等着、进行中的任务，再加 " + PHONE_CONFIRM_FLAG + " 重跑")


def cable_queue() -> list[str]:
    """数据线 TaskBook 里还没跑完的任务（waiting、running）。迁移后才跑会把 output/… 建回来，所以必须是空的。
    直接读 SPARK_HOME/cable-tasks.json（不起 TaskBook，免得改它）。读不出来算有问题。"""
    p = os.path.join(paths.spark_home(), CABLE_TASKS)
    if not os.path.exists(p):
        return []
    data = _load_json(p, None)
    if not isinstance(data, dict):
        return [f"{p} 读不出来，确认不了数据线任务队列是空的"]
    return [f"数据线任务 {tid}（{t.get('state')}：{str(t.get('title') or t.get('text') or '')[:40]}）"
            for tid, t in sorted(data.items()) if isinstance(t, dict) and t.get("state") in ("waiting", "running")]


# ---------------------------------------------------------------- 计划：对照表

def _listdir(path: str) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def _state(vault_root: str, src: str, dst: str) -> str:
    has_src, has_dst = os.path.lexists(_abs(vault_root, src)), os.path.lexists(_abs(vault_root, dst))
    if has_src and not has_dst:
        return "move"
    if has_dst and not has_src:
        return "already"
    return "collision" if has_src else "missing"


def discover_moves(vault_root: str) -> tuple[list[dict], list[str], list[str]]:
    """从磁盘现算对照表（没搬过的库）。返回 (moves, blockers, notes)。
    每条：from、to（相对库根）、kind（file/dir）、alias（files/prefix）、group（文件夹名或空）。"""
    spark_dir = os.path.join(vault_root, SPARK)
    moves, blockers, notes = [], [], []
    out_dir = _abs(vault_root, OUTPUT)
    by_stem: dict = {}
    stem_group = {s: g for g, stems in GROUPS.items() for s in stems}
    for name in _listdir(out_dir):
        if name.startswith("."):
            continue
        full = os.path.join(out_dir, name)
        rel = f"{OUTPUT}/{name}"
        is_dir = os.path.isdir(full) and not os.path.islink(full)
        if name == ol.REVIEW_DIR and is_dir:
            moves.append({"from": rel, "to": REVIEW_NEW, "kind": "dir", "alias": "prefix", "group": ""})
            continue
        if name == SCALE_ACROSS and is_dir:
            moves.append({"from": rel, "to": f"{INSIGHT}/{SCALE_GROUP}", "kind": "dir", "alias": "prefix",
                          "group": SCALE_GROUP})
            continue
        stem = _stem(name)
        g = stem_group.get(stem)
        if g:
            moves.append({"from": rel, "to": f"{INSIGHT}/{g}/{name}", "kind": "dir" if is_dir else "file",
                          "alias": "prefix" if is_dir else "files", "group": g})
            continue
        if is_dir:
            blockers.append(f"output/ 里有不认识的文件夹 {name}（不在确认过的文件夹表里），先确认放哪")
            continue
        by_stem.setdefault(stem, []).append(name)
        moves.append({"from": rel, "to": f"{INSIGHT}/{name}", "kind": "file", "alias": "files", "group": ""})
    for stem, names in sorted(by_stem.items()):
        if len(names) > 1:
            blockers.append(f"output/ 里 {stem} 有 {len(names)} 个文件（{'、'.join(names)}），是多文件报告，"
                            "但不在确认过的文件夹表里")
    for g, stems in GROUPS.items():
        if not any(m["group"] == g for m in moves) and not os.path.isdir(_abs(vault_root, f"{INSIGHT}/{g}")):
            notes.append(f"确认过的文件夹「{g}」没有对应的文件，不建")
    if not any(m["group"] == SCALE_GROUP for m in moves) \
            and not os.path.isdir(_abs(vault_root, f"{INSIGHT}/{SCALE_GROUP}")):
        notes.append(f"output/{SCALE_ACROSS}/ 不在，「{SCALE_GROUP}」不建")
    b_old = brief_old_rel(spark_dir)
    if os.path.isdir(_abs(vault_root, b_old)) or os.path.isdir(_abs(vault_root, BRIEF_NEW)):
        moves.append({"from": b_old, "to": BRIEF_NEW, "kind": "dir", "alias": "prefix", "group": ""})
    else:
        notes.append(f"{b_old}/ 不在，没有简报要搬")
    return moves, blockers, notes


def build_pm(moves: list[dict]) -> rv.PathMap:
    prefixes = {m["from"] + "/": m["to"] + "/" for m in moves if m["alias"] == "prefix"}
    files = {m["from"]: m["to"] for m in moves if m["alias"] == "files"}
    return rv.PathMap(prefixes, files)


# ---------------------------------------------------------------- 计划：链接

# relayout_vault._MDLINK 的链接文字里不认转义的方括号（简报的 [\[1\]](<../x.md>) 就是这样），这里补认
_MDLINK_ESC = re.compile(r"(!?\[(?:\\.|[^\]\\\n])*\])\((<[^>\n]+>|[^)\s]+)((?:\s+\"[^\"\n]*\")?)\)")
_CANVAS_STR = re.compile(r'"((?:output|Spark)/[^"\\\n]+)"')


def _fwd_any(pm: rv.PathMap, ctx: rv.LinkCtx, base: str, has_md: bool) -> Optional[str]:
    """库路径 base（可能省了 .md）换新位置：目标确实在（旧位置或已经搬到新位置）、确实搬了才换；否则返回 None。"""
    cands = (base,) if has_md else (base + ".md", base)
    cand = next((c for c in cands if ctx.exists_old(c)), None)
    if cand is None:
        return None   # 本来就断的链接不碰
    new = pm.fwd(cand)
    if new == cand:
        return None
    return new[:-3] if (cand.endswith(".md") and not has_md and cand != base) else new


def rewrite_escaped_md(text: str, src_old: str, src_new: str, ctx: rv.LinkCtx) -> tuple[str, Counter]:
    """链接文字里带转义方括号的 Markdown 链接（[\\[1\\]](…)）：按 relayout_vault 的同一套规则改。代码块里的不改。"""
    c: Counter = Counter()
    if "\\]" not in text or "](" not in text:
        return text, c
    kept: list = []
    if "`" in text:
        text, kept = rv._mask_code(text)

    def md(m: re.Match) -> str:
        new = rv._new_md_link(m.group(2), src_old, src_new, ctx)
        if new is None:
            return m.group(0)
        c["md_link"] += 1
        return f"{m.group(1)}({new}{m.group(3)})"
    text = _MDLINK_ESC.sub(md, text)
    return rv._unmask(text, kept), c


def rewrite_output_refs(text: str, ext: str, pm: rv.PathMap, ctx: rv.LinkCtx) -> tuple[str, Counter]:
    """relayout_vault.rewrite_text 只认 Spark/ 开头的库路径；这里补上 output/ 开头的：[[output/…]]、
    obsidian://…file=output%2F…，以及 .canvas/.base 里写成字符串的库路径。代码块里的不改。"""
    c: Counter = Counter()
    if OUTPUT + "/" not in text and "output%2F" not in text.replace("%2f", "%2F") and ext not in rv.TEXT_PATH_EXTS:
        return text, c
    kept: list = []
    if ext == ".md" and "`" in text:
        text, kept = rv._mask_code(text)

    def wiki(m: re.Match) -> str:
        target, rest = rv._split_target(m.group(2))
        t = target.strip()
        if not t.startswith(OUTPUT + "/"):
            return m.group(0)
        has_md = t.endswith(".md")
        new = _fwd_any(pm, ctx, t, has_md)
        if new is None:
            return m.group(0)
        c["wiki_output"] += 1
        lead = target[:len(target) - len(target.lstrip())]
        trail = target[len(target.rstrip()):]
        return f"{m.group(1)}[[{lead}{new}{trail}{rest}]]"
    if "[[" in text:
        text = rv._WIKI.sub(wiki, text)

    def obs(m: re.Match) -> str:
        enc = m.group(2)
        dec = urllib.parse.unquote(enc)
        if not dec.startswith(OUTPUT + "/"):
            return m.group(0)
        new = _fwd_any(pm, ctx, dec, dec.endswith(".md") or ctx.exists_old(dec))
        if new is None:
            return m.group(0)
        c["obsidian_uri_output"] += 1
        safe = rv._JS_SAFE if ("%2F" in enc.upper() or "/" not in enc) else "/" + rv._JS_SAFE
        return m.group(1) + urllib.parse.quote(new, safe=safe)
    if "obsidian://" in text:
        text = rv._OBS_URI.sub(obs, text)

    if ext in rv.TEXT_PATH_EXTS:
        def s(m: re.Match) -> str:
            p = m.group(1)
            new = pm.fwd(p)
            if new == p or not ctx.exists_old(p):
                return m.group(0)
            c["text_path"] += 1
            return f'"{new}"'
        text = _CANVAS_STR.sub(s, text)
    return rv._unmask(text, kept), c


def scan_rewrites(vault_root: str, pm: rv.PathMap) -> dict:
    """全库（不进点开头的文件夹）找要改的文件。文件现在在旧位置或新位置（接着做时）都行。"""
    ctx = rv.LinkCtx(vault_root, pm, {}, [], set())
    items, counts, by_area = [], Counter(), Counter()
    samples: list = []
    brief_links = 0
    for here, dirs, files in os.walk(vault_root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if fn.startswith(".") or not fn.endswith(LINK_EXTS):
                continue
            full = os.path.join(here, fn)
            cur = _nfc(os.path.relpath(full, vault_root).replace(os.sep, "/"))
            data = _read_bytes(full)
            if data is None:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not any(s in text for s in ("[[", "](", "obsidian://", OUTPUT + "/", SPARK + "/")):
                continue
            old = pm.rev(cur)
            new = pm.fwd(old)
            out, c, smp = rv.rewrite_text(text, old, new, ctx)
            if fn.endswith(".md"):
                out, c1 = rewrite_escaped_md(out, old, new, ctx)
                c.update(c1)
            out, c2 = rewrite_output_refs(out, os.path.splitext(fn)[1], pm, ctx)
            c.update(c2)
            if out == text:
                continue
            counts.update(c)
            area = "简报" if new.startswith(BRIEF_NEW + "/") else ("报告" if new.startswith(NEW_ROOT + "/") else "其它")
            by_area[area] += 1
            if area == "简报":
                brief_links += c.get("md_link", 0)
            for x in smp:
                if len(samples) < 40:
                    samples.append(x)
            items.append({"at": cur, "to": new, "before": _sha(data), "text": out, "kinds": dict(c)})
    return {"items": items, "counts": dict(counts), "files": dict(by_area), "samples": samples,
            "brief_links": brief_links}


# ---------------------------------------------------------------- 计划：索引

def _old_table() -> dict:
    return vault_moves.load(vault_moves.moves_path())


def index_counts(vault_root: str, pm: rv.PathMap) -> dict:
    spark_dir = os.path.join(vault_root, SPARK)
    out: dict = {}
    tags = _load_json(os.path.join(spark_dir, ".tags.json"), {})
    for sect in ("docs", "sources"):
        d = tags.get(sect) if isinstance(tags, dict) else None
        if isinstance(d, dict):
            out[f".tags.json {sect}"] = [sum(1 for k in d if pm.fwd_spark(k) != k), len(d)]
    rel = _load_json(os.path.join(spark_dir, ".related.json"), {})
    docs = rel.get("docs") if isinstance(rel, dict) else None
    if isinstance(docs, dict):
        vals = sum(1 for v in docs.values() for it in (v or []) if isinstance(it, dict)
                   and isinstance(it.get("p"), str) and pm.fwd_spark(it["p"]) != it["p"])
        out[".related.json docs"] = [sum(1 for k in docs if pm.fwd_spark(k) != k), len(docs), vals]
    rw = _old_table().get("rewritten") or {}
    out["别名表 rewritten 要改键"] = [sum(1 for k in rw if pm.fwd(k) != k), len(rw)]
    from core import clips
    for folder in clips.CLIP_DIRS:
        _, ec = rv.edits_changes(_load_json(clips.edits_path(vault_root, folder), None), pm)
        _, rc = rv.renames_changes(_load_json(clips.journal_path(vault_root, folder), None), pm)
        if ec or rc:
            out[f"{folder} 修改记录 / 迁移记录"] = [sum(ec.values()), sum(rc.values())]
    out["cable-staging 空文件夹"] = rv._empty_dirs(os.path.join(paths.spark_home(), "cable-staging", "vault"))
    return out


# ---------------------------------------------------------------- 计划（总）

def snapshots_dir() -> str:
    return rv.snapshots_dir()


def find_resumable(vault_root: str) -> Optional[str]:
    """这个库上一次没做完（started、locked_done）的 snapshot；没有是 None。"""
    want = os.path.realpath(vault_root)
    for n in sorted((n for n in _listdir(snapshots_dir()) if n.startswith(SNAP_PREFIX)), reverse=True):
        snap = os.path.join(snapshots_dir(), n)
        plan = _load_json(os.path.join(snap, "plan.json"), {}) or {}
        if plan.get("vault_root") != want:
            continue
        return snap if rv._snap_state(snap).get("phase") in ("started", "locked_done") else None
    return None


def build_plan(vault_root: str, *, snap: Optional[str] = None) -> dict:
    """只读：算出整个计划。snap：上一次没做完的 snapshot（按它存下的对照表接着做）。"""
    vault_root = os.path.abspath(vault_root)
    spark_dir = os.path.join(vault_root, SPARK)
    if not os.path.isdir(spark_dir):
        raise RelayoutError(f"没有 Spark/ 文件夹：{spark_dir}")
    saved = (_load_json(os.path.join(snap, "plan.json"), {}) or {}) if snap else {}
    if saved.get("moves"):
        moves = [dict(m) for m in saved["moves"]]
        blockers, notes = [], []
        known = {m["from"] for m in moves}
        extra, eb, _ = discover_moves(vault_root)    # 上次之后又冒出来的
        for m in extra:
            if m["from"] not in known:
                moves.append(m)
        blockers += eb
    else:
        moves, blockers, notes = discover_moves(vault_root)
    targets = Counter(m["to"] for m in moves)
    for m in moves:
        m["state"] = _state(vault_root, m["from"], m["to"])
        if targets[m["to"]] > 1:
            blockers.append(f"撞名：好几样东西都要搬到 {m['to']}")
        elif m["state"] == "collision":
            blockers.append(f"撞名：{m['to']} 已经有了（{m['from']} 也还在）")
        elif m["state"] == "missing":
            blockers.append(f"{m['from']} 和 {m['to']} 都不在")
    pending = [m for m in moves if m["state"] == "move"]
    if pending:
        q = cable_queue()
        if q:
            blockers.append(f"数据线还有 {len(q)} 个任务没跑完，迁移后才跑会把 output/ 建回来；先同步完再迁移："
                            + "；".join(q[:5]))
    mk = marker_path(vault_root)
    if os.path.lexists(mk) and pending:   # 续跑（started、locked_done）也算：标记在就是新布局已经生效
        blockers.append(f"标记 {os.path.relpath(mk, vault_root)} 已经在，但还有 {len(pending)} 样没搬")
    groups = sorted({m["group"] for m in moves if m["group"] and m["group"] != SCALE_GROUP})
    mkdirs = [NEW_ROOT, INSIGHT] + [f"{INSIGHT}/{g}" for g in groups]
    out_dir = _abs(vault_root, OUTPUT)
    trash = []
    if os.path.lexists(os.path.join(out_dir, BACKUPS)):
        trash.append(f"{OUTPUT}/{BACKUPS}")
    elif saved.get("trash"):
        notes.append(f"{OUTPUT}/{BACKUPS} 已经不在（进过废纸篓），跳过")
    cleanup_from = f"{OUTPUT}/{CLEANUP}"
    cleanup_to = f"{NEW_ROOT}/{CLEANUP}"
    cleanup = os.path.isfile(_abs(vault_root, cleanup_from)) and not os.path.lexists(_abs(vault_root, cleanup_to))
    pm = build_pm(moves)
    rw = scan_rewrites(vault_root, pm)
    return {
        "vault_root": os.path.realpath(vault_root), "resume": snap or "",
        "moves": moves, "mkdirs": mkdirs, "groups": groups, "trash": trash,
        "cleanup": {"from": cleanup_from, "to": cleanup_to, "copy": cleanup},
        "summary": {
            "洞察分析 文件夹": len(groups) + (1 if any(m["group"] == SCALE_GROUP for m in moves) else 0),
            "洞察分析 单文件": sum(1 for m in moves if m["to"].startswith(INSIGHT + "/") and not m["group"]),
            "放进 10 个文件夹的文件": sum(1 for m in moves if m["group"] and m["group"] != SCALE_GROUP),
            "Scale Across 文件夹": sum(1 for m in moves if m["group"] == SCALE_GROUP),
            "简报": _count_md(vault_root, moves, BRIEF_NEW),
            "复盘": _count_md(vault_root, moves, REVIEW_NEW),
            "要搬": len(pending), "已经搬过": sum(1 for m in moves if m["state"] == "already"),
            "进废纸篓": len(trash)},
        "rewrites": rw, "indexes": index_counts(vault_root, pm),
        "marker": os.path.relpath(mk, vault_root).replace(os.sep, "/"),
        "blockers": blockers, "notes": notes,
    }


def _count_md(vault_root: str, moves: list[dict], to: str) -> int:
    m = next((m for m in moves if m["to"] == to), None)
    if not m:
        return 0
    here = _abs(vault_root, m["from"] if m["state"] == "move" else m["to"])
    return sum(1 for n in _listdir(here) if n.endswith(".md") and not n.startswith("."))


def signature(plan: dict) -> str:
    sig = {"moves": [(m["from"], m["to"], m["state"]) for m in plan["moves"]], "trash": plan["trash"],
           "cleanup": plan["cleanup"]["copy"],
           "rw": sorted((i["at"], i["before"]) for i in plan["rewrites"]["items"])}
    return _sha(json.dumps(sig, ensure_ascii=False, sort_keys=True).encode("utf-8"))


# ---------------------------------------------------------------- 动手

def new_snapshot(plan: dict) -> str:
    snap = os.path.join(snapshots_dir(), SNAP_PREFIX + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4])
    os.makedirs(os.path.join(snap, "files"), exist_ok=True)
    rv.write_bytes(os.path.join(snap, "plan.json"), _dumps({
        "vault_root": plan["vault_root"], "created_at": _now(), "tool": "relayout_output",
        "moves": [{k: m[k] for k in ("from", "to", "kind", "alias", "group")} for m in plan["moves"]],
        "trash": plan["trash"]}))
    rv._set_state(snap, phase="started", runs=0)
    return snap


def _no_marker(records: list[dict]) -> list[dict]:
    """标记不按 SHA 撤回（先直接删掉，见 _remove_marker）：撤回清单里去掉它的记录。"""
    return [r for r in records if r.get("kind") != "marker"]


def _remove_marker(vault_root: str) -> bool:
    mk = marker_path(vault_root)
    try:
        os.remove(mk)
    except FileNotFoundError:
        return False
    rv.fsync_dir(os.path.dirname(mk))
    return True


def apply(vault_root: str, plan: dict, *, trash_dir: str = "", check_server: bool = True,
          fetch: Callable[[], Optional[dict]] = msf.fetch_activity, skip_search_index: bool = False,
          phone_tasks_confirmed: bool = False) -> dict:
    """按计划动手（见文件头）。出错抛 RelayoutError（锁里的步骤已经倒着撤回，标记先删）。
    phone_tasks_confirmed：用户确认过手机任务队列是空的（服务关着时读不到，见 PHONE_HINT）。"""
    from core import sync_lock
    vault_root = os.path.abspath(vault_root)
    if plan["blockers"]:
        raise RelayoutError("有不能动手的问题：" + "；".join(plan["blockers"]))
    if not phone_tasks_confirmed and any(m["state"] == "move" for m in plan["moves"]):
        raise RelayoutError(PHONE_HINT)
    if check_server:
        rv.require_server_down(fetch)
    if not trash_dir:
        from core import remote_tasks
        trash_dir = remote_tasks.trash_dir()
    snap = plan.get("resume") or None
    done: Counter = Counter()
    with ExitStack() as locks:
        locks.enter_context(sync_lock.hold(vault_root, "relayout-output"))
        if check_server:
            rv.require_server_down(fetch)
        fresh = build_plan(vault_root, snap=snap)
        if fresh["blockers"]:
            raise RelayoutError("拿锁以后再算一遍有不能动手的问题：" + "；".join(fresh["blockers"]))
        if signature(fresh) != signature(plan):
            raise RelayoutError("拿锁以后再算一遍，计划跟刚才不一样（这期间库变了），什么都没改；重跑一遍看新计划")
        if snap is None:
            snap = new_snapshot(fresh)
        run = int(rv._snap_state(snap).get("runs") or 0) + 1
        rv._set_state(snap, phase="started", runs=run)
        journal = rv.Journal(snap, run)
        rv._clean_tmps(r["path"] for r in journal.records() if r.get("op") == "write" and r.get("path"))
        marker_before = os.path.lexists(marker_path(vault_root))   # 上一次已经写过：搬家早做完了，出错也不删
        try:
            _apply_locked(vault_root, fresh, trash_dir, journal, done)
        except _Crash:
            raise
        except BaseException as e:
            if not marker_before:
                _remove_marker(vault_root)   # 先删这一次写的标记：没搬完绝不能留着它
            failed = rv.undo_records(snap, _no_marker(journal.records(run)))
            if run == 1 and not failed:
                rv._set_state(snap, phase="rolled_back")
            if failed:
                raise RelayoutError(f"中途出错（{type(e).__name__}: {e}），撤回时有 {len(failed)} 步没撤成："
                                    + "；".join(failed) + f"；撤回记录在 {snap}") from e
            raise RelayoutError(f"中途出错（{type(e).__name__}: {e}），这一次做的已经全部撤回"
                                + ("，笔记库跟动手前一样" if run == 1 else
                                   f"；上一次做了的还在，重跑 --apply 接着做（{snap}）")) from e
        rv._set_state(snap, phase="locked_done")
    try:
        _finish(vault_root, done, skip_search_index)
    except Exception as e:  # noqa: BLE001
        raise RelayoutError(f"搬家已经做完，收尾时出错（{type(e).__name__}: {e}）；重跑 --apply 会补做收尾（{snap}）") from e
    rv._set_state(snap, phase="done")
    done["snapshot"] = snap
    return dict(done)


def _apply_locked(vault_root: str, plan: dict, trash_dir: str, journal: rv.Journal, done: Counter) -> None:
    from core import clips
    pm = build_pm(plan["moves"])
    # 1. 废纸篓
    for rel in plan["trash"]:
        full = _abs(vault_root, rel)
        if not os.path.lexists(full):
            continue
        os.makedirs(trash_dir, exist_ok=True)
        dest = rv.trash_dest(trash_dir, full)
        journal.add({"op": "trash", "src": full, "dst": dest})   # 先记目标路径再挪
        shutil.move(full, dest)
        rv.fsync_dir(os.path.dirname(full))
        done["trashed"] += 1
    _checkpoint("trash")
    # 2. 建文件夹
    for rel in plan["mkdirs"]:
        p = _abs(vault_root, rel)
        if not os.path.isdir(p):
            journal.add({"op": "mkdir", "path": p})
            os.mkdir(p)
            done["mkdir"] += 1
    _checkpoint("mkdir")
    # 3. 搬
    for m in plan["moves"]:
        if m["state"] != "move":
            done["already_moved"] += m["state"] == "already"
            continue
        src, dst = _abs(vault_root, m["from"]), _abs(vault_root, m["to"])
        if os.path.lexists(dst):
            raise RelayoutError(f"撞名：{m['to']}")
        journal.add({"op": "rename", "src": src, "dst": dst})
        os.rename(src, dst)
        rv.fsync_dir(os.path.dirname(dst))
        done["moved"] += 1
        _checkpoint("move")
    rv.fsync_dir(_abs(vault_root, OUTPUT))
    _checkpoint("moves")
    # 4. .cleanup.json 复制一份到新位置
    c = plan["cleanup"]
    if c["copy"]:
        data = _read_bytes(_abs(vault_root, c["from"]))
        if data is not None and not os.path.lexists(_abs(vault_root, c["to"])):
            journal.write(_abs(vault_root, c["to"]), data, kind="state")
            done["cleanup_copied"] = 1
    _checkpoint("cleanup")
    # 5. 改链接
    for it in plan["rewrites"]["items"]:
        path = _abs(vault_root, it["to"])
        cur = _read_bytes(path)
        if cur is None or _sha(cur) != it["before"]:
            raise RelayoutError(f"{it['to']} 在算计划以后变了，不改它")
        journal.write(path, it["text"].encode("utf-8"), kind="content", vrel=it["to"])
        done["rewritten_files"] += 1
    _checkpoint("rewrite")
    # 6. 剪藏、论文的修改记录和迁移记录
    for folder in clips.CLIP_DIRS:
        if not os.path.isdir(_abs(vault_root, folder)):
            continue
        with clips.journal_lock(vault_root, folder):
            ep = clips.edits_path(vault_root, folder)
            new, cnt = rv.edits_changes(_load_json(ep, None), pm)
            if new is not None:
                journal.write(ep, json.dumps(new, ensure_ascii=False).encode("utf-8"), kind="state")
                done["edits_keys"] += cnt.get("keys", 0)
            jp = clips.journal_path(vault_root, folder)
            new, cnt = rv.renames_changes(_load_json(jp, None), pm)
            if new is not None:
                journal.write(jp, _dumps(new), kind="state")
                done["clip_journal"] += sum(cnt.values())
    _checkpoint("clips")
    # 7. 标签、相关推荐改键（键相对 Spark/）
    _rekey_indexes(vault_root, pm, journal, done)
    _checkpoint("indexes")
    # 8. 别名表
    table = moves_table(plan, journal)
    data = _dumps(table)
    os.makedirs(os.path.dirname(vault_moves.moves_path()), exist_ok=True)
    journal.write(vault_moves.moves_path(), data, kind="state")
    journal.write(_abs(vault_root, vault_moves.MIRROR_REL), data, kind="state")
    done["moves_files"] = len(table["files"])
    done["moves_prefixes"] = len(table["prefixes"])
    done["moves_rewritten"] = len(table["rewritten"])
    _checkpoint("moves_table")
    # 9. 标记：最后写（在它之前出错、断电，新布局都不会生效）
    journal.write(marker_path(vault_root), marker_bytes(), kind="marker")
    done["marker"] = 1
    _checkpoint("marker")


def _rekey_indexes(vault_root: str, pm: rv.PathMap, journal: rv.Journal, done: Counter) -> None:
    from core import related_store, tags
    tp = tags.path(vault_root)
    with tags._WRITE_LOCK:
        data, state = tags._read(tp)
        if state == "":
            n = 0
            for sect in ("docs", "sources"):
                new: dict = {}
                for k, v in (data.get(sect) or {}).items():
                    nk = pm.fwd_spark(k)
                    n += nk != k
                    if nk in new and isinstance(v, list):
                        new[nk] = list(dict.fromkeys(list(new[nk]) + list(v)))
                    else:
                        new[nk] = v
                data[sect] = new
            if n:
                journal.write(tp, _dumps(data), kind="index")
                done["tags_keys"] = n
        elif os.path.exists(tp):
            done["tags_skipped"] = state
    rp = related_store.path(vault_root)
    if os.path.isfile(rp):
        rel = related_store.load(vault_root)
        n = 0
        docs: dict = {}
        for k, recs in rel["docs"].items():
            nk = pm.fwd_spark(k)
            n += nk != k
            new_recs = []
            for r in recs:
                np_ = pm.fwd_spark(r["p"])
                n += np_ != r["p"]
                new_recs.append(dict(r, p=np_))
            docs[nk] = new_recs
        if n:
            journal.write(rp, related_store.dumps({"version": related_store.VERSION, "docs": docs}).encode("utf-8"),
                          kind="index")
            done["related_changed"] = n


def moves_table(plan: dict, journal: rv.Journal) -> dict:
    """别名表：原来的表加上这次的 files、prefixes、rewritten；原来 rewritten 里搬走了的键换新路径。"""
    table = json.loads(json.dumps(_old_table()))
    pm = build_pm(plan["moves"])
    table.setdefault("prefixes", {}).update(pm.prefixes)
    table.setdefault("files", {}).update(pm.files)
    rw: dict = {}
    for k, v in (table.get("rewritten") or {}).items():
        nk = pm.fwd(k)
        if nk in rw and nk != k:
            continue   # 新路径已经有一条（这次改写过的会在下面盖上）
        rw[nk] = v
    for r in journal.records():
        if r.get("op") == "write" and r.get("kind") == "content" and r.get("vrel") and r.get("before"):
            prev = rw.get(r["vrel"])
            before = [r["before"], *r.get("chain", [])]
            if prev and prev.get("after") == r["before"]:
                before = list(prev.get("before") or []) + before   # 之前搬家改过一次：两次的改前都认
            elif prev and prev.get("after") == r["after"]:
                before = list(prev.get("before") or []) + before   # 续跑：表里已经有这一条（带着更早的改前），全留着
            rw[r["vrel"]] = {"before": [b for b in dict.fromkeys(before) if b != r["after"]], "after": r["after"]}
    table["rewritten"] = rw
    table["version"] = vault_moves.VERSION
    table["moved_at"] = table.get("moved_at") or _now()
    return vault_moves.normalize(table)


def _finish(vault_root: str, done: Counter, skip_search_index: bool) -> None:
    if not skip_search_index:
        from core import search_index
        db = search_index.default_path()
        if os.path.isfile(db):
            idx = search_index.SearchIndex(db, vault_root)
            try:
                res = idx.refresh()
                done["search_index"] = json.dumps(res, ensure_ascii=False) if isinstance(res, dict) else str(res)
            finally:
                idx.close()
    staging = os.path.join(paths.spark_home(), "cable-staging", "vault")
    if os.path.isdir(staging):
        before = rv._empty_dirs(staging)
        from core import cable_sync
        cable_sync._prune_empty_dirs(staging)
        done["staging_empty_removed"] = before - rv._empty_dirs(staging)


# ---------------------------------------------------------------- 撤回

def undo_snapshot(snap: str, *, check_server: bool = True,
                  fetch: Callable[[], Optional[dict]] = msf.fetch_activity, skip_search_index: bool = False) -> list[str]:
    """先删标记，再按 journal 倒着撤回全部。搬家以后又改过的文件不动，列进返回的清单。
    撤回后全文索引再刷新一次（索引不在撤回记录里，按磁盘重算）。"""
    from core import clips
    snap = rv.resolve_snapshot(snap)
    if check_server:
        rv.require_server_down(fetch, "--undo")
    recs = rv.Journal(snap, 0).records()
    if not recs:
        raise RelayoutError(f"{snap} 里没有撤回记录")
    plan = _load_json(os.path.join(snap, "plan.json"), {}) or {}
    if plan.get("tool") != "relayout_output":
        raise RelayoutError(f"{snap} 不是 relayout_output 的撤回记录")
    vault_root = plan.get("vault_root") or ""
    failed: list[str] = []
    with ExitStack() as locks:
        if vault_root:
            from core import sync_lock
            locks.enter_context(sync_lock.hold(vault_root, "relayout-output-undo"))
            for folder in clips.CLIP_DIRS:
                if os.path.isdir(_abs(vault_root, folder)):
                    locks.enter_context(clips.journal_lock(vault_root, folder))
            _remove_marker(vault_root)   # 第一步：先让新布局失效
        for r in recs:   # 标记的记录也可能指向别的路径（core 里定义的 marker_path）：照样先删
            if r.get("op") == "write" and r.get("kind") == "marker" and os.path.lexists(r["path"]):
                try:
                    os.remove(r["path"])
                except OSError as e:
                    failed.append(f"标记 {r['path']} 删不掉：{e}")
        for r in recs:   # 迁移后有人删了 output/（或 Spark/信息/）：先把要挪回去的上一级建出来
            if r.get("op") in ("rename", "trash") and r.get("dst") and os.path.lexists(r["dst"]) \
                    and not os.path.lexists(r["src"]):
                os.makedirs(os.path.dirname(r["src"]), exist_ok=True)
        failed += rv.undo_records(snap, _no_marker(recs))
    rv._set_state(snap, phase="undone" if not failed else "undo_partial")
    if vault_root and not skip_search_index:
        try:
            _finish(vault_root, Counter(), False)
        except Exception as e:  # noqa: BLE001
            failed.append(f"全文索引没刷新成（{type(e).__name__}: {e}）；起服务后会自己刷新")
    return failed


# ---------------------------------------------------------------- 核对

_MD_LINK = _MDLINK_ESC


def _brief_links(vault_root: str) -> dict:
    """Spark/报告/简报/*.md 里的相对链接：能打开几处、打不开几处（列前 20 个）。"""
    d = _abs(vault_root, BRIEF_NEW)
    ok, bad, bad_list = 0, 0, []
    for fn in _listdir(d):
        if not fn.endswith(".md") or fn.startswith("."):
            continue
        text = (_read_bytes(os.path.join(d, fn)) or b"").decode("utf-8", "replace")
        text, _ = rv._mask_code(text) if "`" in text else (text, [])
        for m in _MD_LINK.finditer(text):
            url = m.group(2)
            raw = url[1:-1] if url.startswith("<") and url.endswith(">") else url
            if not raw or raw.startswith(("#", "/")) or rv._SCHEME.match(raw):
                continue
            path = raw.partition("#")[0]
            dec = path if url.startswith("<") else urllib.parse.unquote(path)
            if os.path.lexists(os.path.normpath(os.path.join(d, dec))):
                ok += 1
            else:
                bad += 1
                if len(bad_list) < 20:
                    bad_list.append(f"{fn}: {dec}")
    return {"ok": ok, "broken": bad, "broken_samples": bad_list}


def verify(vault_root: str) -> dict:
    """只读核对：标记、output/ 剩什么、每条搬了没有、简报链接、别名表。problems 为空才算过。"""
    vault_root = os.path.abspath(vault_root)
    problems = []
    mk = marker_path(vault_root)
    marker = _load_json(mk, None)
    if marker is None:
        problems.append("标记不在（或读不出来）")
    elif json.dumps(marker, ensure_ascii=False).encode("utf-8") != marker_bytes():
        problems.append(f"标记内容不对：{marker}")
    left = [n for n in _listdir(_abs(vault_root, OUTPUT)) if not n.startswith(".")]
    if left:
        problems.append(f"output/ 里还剩 {len(left)} 样不是点开头的：{'、'.join(left[:10])}")
    if os.path.lexists(_abs(vault_root, f"{OUTPUT}/{BACKUPS}")):
        problems.append(f"{OUTPUT}/{BACKUPS} 还在")
    b_old = brief_old_rel(os.path.join(vault_root, SPARK))
    if os.path.lexists(_abs(vault_root, b_old)):
        problems.append(f"{b_old} 还在")
    table = vault_moves.load(vault_moves.moves_path())
    insight = _abs(vault_root, INSIGHT)
    names = [n for n in _listdir(insight) if not n.startswith(".")]
    dirs = [n for n in names if os.path.isdir(os.path.join(insight, n))]
    # 这次的对照（从别名表里认出来：新路径在 Spark/报告/ 下的）
    ours_files = {k: v for k, v in table["files"].items() if v.startswith(NEW_ROOT + "/")}
    ours_pref = {k: v for k, v in table["prefixes"].items() if v.startswith(NEW_ROOT + "/")}
    want_dirs = sorted({v[len(INSIGHT) + 1:].split("/")[0] for v in [*ours_files.values(), *ours_pref.values()]
                        if v.startswith(INSIGHT + "/") and v[len(INSIGHT) + 1:].strip("/").count("/") >= 1
                        or v.rstrip("/") == f"{INSIGHT}/{SCALE_GROUP}"})
    missing_dirs = [g for g in want_dirs if g not in dirs]
    if missing_dirs:
        problems.append(f"洞察分析/ 少了文件夹：{'、'.join(missing_dirs)}")
    not_moved = [k for k, v in ours_files.items()
                 if os.path.lexists(_abs(vault_root, k)) or not os.path.lexists(_abs(vault_root, v))]
    not_moved += [k for k, v in ours_pref.items()
                  if os.path.lexists(_abs(vault_root, k[:-1])) or not os.path.isdir(_abs(vault_root, v[:-1]))]
    if not_moved:
        problems.append(f"别名表里有 {len(not_moved)} 条没搬对：{'、'.join(not_moved[:10])}")
    if not ours_files and not ours_pref:
        problems.append("别名表里没有指向 Spark/报告/ 的条目")
    bad_resolve = [k for k, v in ours_files.items() if vault_moves.resolve_moved(k, table) != v]
    if bad_resolve:
        problems.append(f"别名表换不到新路径：{'、'.join(bad_resolve[:10])}")
    rw_old = [k for k in table["rewritten"] if k.startswith(OUTPUT + "/")
              and vault_moves.resolve_moved(k, table) != k]
    if rw_old:
        problems.append(f"别名表 rewritten 还有 {len(rw_old)} 个旧键：{'、'.join(rw_old[:5])}")
    links = _brief_links(vault_root)
    spark_dir = os.path.join(vault_root, SPARK)
    left_idx = Counter()
    tags = _load_json(os.path.join(spark_dir, ".tags.json"), {})
    olds = tuple(k[len(SPARK) + 1:] for k in ours_pref if k.startswith(SPARK + "/"))
    for sect in ("docs", "sources"):
        for k in ((tags.get(sect) or {}) if isinstance(tags, dict) else {}):
            if olds and k.startswith(olds):
                left_idx[f".tags.json {sect}"] += 1
    rel = _load_json(os.path.join(spark_dir, ".related.json"), {})
    for k in ((rel.get("docs") or {}) if isinstance(rel, dict) else {}):
        if olds and k.startswith(olds):
            left_idx[".related.json"] += 1
    if left_idx:
        problems.append(f"索引里还有旧键：{dict(left_idx)}")
    return {"ok": not problems, "problems": problems, "marker": marker,
            "output_left": [n for n in _listdir(_abs(vault_root, OUTPUT))],
            "洞察分析 文件夹": len(dirs), "洞察分析 单文件": len(names) - len(dirs),
            "洞察分析 .md（两层内）": _count_md_2(insight),
            "简报": sum(1 for n in _listdir(_abs(vault_root, BRIEF_NEW)) if n.endswith(".md")),
            "复盘": sum(1 for n in _listdir(_abs(vault_root, REVIEW_NEW)) if n.endswith(".md")),
            "brief_links": links,
            "moves_table": {"files": len(table["files"]), "prefixes": len(table["prefixes"]),
                            "rewritten": len(table["rewritten"])}}


def _count_md_2(root: str) -> int:
    """root 下第一层、第二层的 .md（Scale Across 的来源子文件夹在第三层，不算）。"""
    n = 0
    for name in _listdir(root):
        full = os.path.join(root, name)
        if name.startswith("."):
            continue
        if os.path.isdir(full):
            n += sum(1 for x in _listdir(full) if x.endswith(".md") and not x.startswith("."))
        elif name.endswith(".md"):
            n += 1
    return n


# ---------------------------------------------------------------- 打印

def public_plan(plan: dict) -> dict:
    p = dict(plan)
    rw = dict(plan["rewrites"])
    rw["items"] = [{k: v for k, v in i.items() if k != "text"} for i in rw["items"]]
    p["rewrites"] = rw
    return p


def format_plan(plan: dict) -> str:
    s = plan["summary"]
    lines = []
    if plan["resume"]:
        lines.append(f"上一次没做完：{plan['resume']}（--apply 按它的对照表接着做）")
    lines += ["| 步骤 | 数量 |", "|---|---|"]
    for k, v in s.items():
        lines.append(f"| {k} | {v} |")
    lines.append(f"| 要建的文件夹 | {sum(1 for d in plan['mkdirs'] if not os.path.isdir(_abs(plan['vault_root'], d)))} |")
    lines.append(f"| 复制 .cleanup.json | {'是' if plan['cleanup']['copy'] else '否'} |")
    lines.append(f"| 改链接的文件 | {len(plan['rewrites']['items'])} |")
    lines.append(f"| 　简报里改写的相对链接 | {plan['rewrites']['brief_links']} |")
    for k, v in sorted(plan["rewrites"]["counts"].items()):
        lines.append(f"| 　链接：{k} | {v} |")
    for k, v in sorted(plan["rewrites"]["files"].items()):
        lines.append(f"| 　文件在：{k} | {v} |")
    for k, v in plan["indexes"].items():
        lines.append(f"| {k} | {v if not isinstance(v, list) else ' / '.join(map(str, v))} |")
    lines.append(f"| 标记（最后写） | {plan['marker']} |")
    lines += ["", "新旧路径（相对库根）："]
    for m in plan["moves"]:
        lines.append(f"  [{m['state']}] {m['from']} → {m['to']}")
    for t in plan["trash"]:
        lines.append(f"  [trash] {t} → 废纸篓")
    smp = plan["rewrites"]["samples"]
    if smp:
        lines += ["", "链接改写样例："]
        for x in smp[:6]:
            lines.append(f"  [{x['kind']}] {x['file']}：{x['from']!r} → {x['to']!r}")
    for n in plan["notes"]:
        lines.append(f"注意：{n}")
    lines.append(f"不能动手的问题：{len(plan['blockers'])} 个")
    for b in plan["blockers"]:
        lines.append(f"不能动手：{b}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="报告搬家 output/ → Spark/报告/（默认只出计划）")
    ap.add_argument("--vault", default="", help="笔记库根目录（默认同 Spark 设置）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--verify", action="store_true", help="只读核对搬完的结果")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-server-check", action="store_true", help="试跑临时副本用：不问 Spark 服务")
    ap.add_argument("--trash-dir", default="", help="试跑用：要进废纸篓的挪到这里")
    ap.add_argument("--skip-search-index", action="store_true")
    ap.add_argument(PHONE_CONFIRM_FLAG, dest="phone_ok", action="store_true",
                    help="确认手机任务队列（GitHub Issue）是空的；--apply 要它")
    ap.add_argument("--undo", default="", help="按这个 snapshot 的撤回记录倒着撤回（服务没开时）")
    args = ap.parse_args(argv)
    root = os.path.abspath(os.path.expanduser(args.vault or vault.vault_root()))
    if args.undo:
        try:
            failed = undo_snapshot(args.undo, check_server=not args.no_server_check,
                                   skip_search_index=args.skip_search_index)
        except RelayoutError as e:
            print(f"没撤回：{e}", file=sys.stderr)
            return 1
        if failed:
            print(f"撤回完了，有 {len(failed)} 处没动（搬家以后又改过、或者新旧两处都在），请手工处理：")
            for f in failed:
                print(f"  - {f}")
            return 1
        print("撤回完了")
        return 0
    if args.verify:
        res = verify(root)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res["ok"] else 1
    snap = find_resumable(root)
    try:
        plan = build_plan(root, snap=snap)
    except RelayoutError as e:
        print(f"出错：{e}", file=sys.stderr)
        return 2
    print(json.dumps(public_plan(plan), ensure_ascii=False, indent=1) if args.json else format_plan(plan))
    if not args.apply:
        return 1 if plan["blockers"] else 0
    if plan["blockers"]:
        print("有不能动手的问题，没有改任何东西", file=sys.stderr)
        return 1
    try:
        done = apply(root, plan, check_server=not args.no_server_check, skip_search_index=args.skip_search_index,
                     trash_dir=args.trash_dir, phone_tasks_confirmed=args.phone_ok)
    except RelayoutError as e:
        print(f"没做完：{e}", file=sys.stderr)
        return 1
    print(json.dumps(done, ensure_ascii=False, indent=1))
    res = verify(root)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
