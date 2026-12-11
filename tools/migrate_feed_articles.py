"""
把笔记库里旧写法的信息文章（Spark/信息跟进/<订阅>/x.md，「## 小结」「## 原文」）换成剪藏写法（core/feed_migrate.py）。

    python3 tools/migrate_feed_articles.py --root <笔记库>                 # 只列计划，不动文件（默认）
    python3 tools/migrate_feed_articles.py --root <笔记库> --apply         # 照计划改
    可选：--report <文件>                          报告另存一份 Markdown
          --cable-cache ~/.spark/cable-sha-cache.json   数据线同步的指纹缓存里去掉改过的文件，下次同步重算
          --allow-running-server                  Spark 服务开着（8760 端口，或 SPARK_PORT 指的端口，有人听）也照改（默认不改）

迁移前：每台手机先同步一次，把发件箱清空；停掉 Spark 服务；迁移时关掉 Obsidian。
迁移后：每台手机再同步一次（每篇改过的文章重下一次）。
同一个笔记库同时只能跑一个 --apply（跟 tools/migrate_times.py 共用剪藏文件夹里的 .migrate-times.lock）。

范围：Spark/信息跟进/<订阅>/ 下直接的 .md（clips.is_feed_article）：不含简报、<订阅>/<订阅>.md 总览页、点开头的文件。
做的事：
1. 每篇照 feed_migrate.convert 换写法；写之前用 feed_migrate.check 逐篇核对（划线、批注、读后感、星标、
   稍后再读、原有的文件头行、读书笔记的每条划线、正文（逐字，连第一行的缩进）、摘要、标题和说明行都没变，
   再转一次结果一样），不过的不改、列出来，退出码 1。原文里也有「## 读后感」这类标题、认不准的，不改、单列。
   符号链接的订阅文件夹、文章不跟进去；每次写之前确认文件真的在 --root 里面。
2. 改写之前先把整个计划记进 Spark/剪藏/.renames.json 的 rewritten：{路径: {"before": [旧 SHA-256], "after": 新 SHA-256}}。
   手机改的是迁移前那一版的，电脑照它认（clips.migrated_from）。中途停下再跑一遍接着改完，结果跟一次跑完一样。
3. 改写过的文件保留原来的修改时间、访问时间和创建时间；原子写入。
4. 再跑一遍什么都不改（幂等）。
不改名、不删文件、不动处理记录（.manifest.json，只读）、不动简报。
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import atomic, clips, feed_migrate, layout  # noqa: E402
from core import manifest as core_manifest  # noqa: E402
from tools import migrate_times as mt  # noqa: E402

SPARK = mt.SPARK
CLIPS = clips.CLIPS_DIR
TRACK = clips.FEED_DIR   # 老名字（Spark/信息跟进），留给还按它拼路径的调用方；范围按 layout.TRACK_DIRNAMES 两个名字都做
SERVER_PORT = mt.SERVER_PORT
BEFORE_NOTE = "迁移前：每台手机先同步一次，把发件箱清空；停掉 Spark 服务；迁移时关掉 Obsidian"
AFTER_NOTE = "迁移后：每台手机再同步一次（改过的文章会重下一次）"
SAMPLES = 3            # 每类列几篇的前后对比
SAMPLE_LINES = 40      # 每篇对比最多列几行

CHECK_FAILED = "核对不过"
CHANGED = "改写"


def server_running(port: int = SERVER_PORT) -> bool:
    return mt.server_running(port)


class Plan:
    def __init__(self) -> None:
        self.writes: dict[str, tuple[str, str]] = {}          # 相对路径 -> (原文, 新文)
        self.notes: dict[str, list[tuple[str, str]]] = {}     # 相对路径 -> convert 的 notes
        self.failed: dict[str, list[str]] = {}                # 相对路径 -> 核对不过的几条
        self.fail_text: dict[str, tuple[str, str]] = {}       # 核对不过的 (原文, 转换结果)，报告里对比用
        self.skipped: list[tuple[str, str]] = []              # (相对路径, 原因)
        self.already: list[str] = []
        self.tidy: dict[str, list[tuple[str, bool]]] = {}     # 手机按剪藏整理显示时受影响的行
        self.problems: list[str] = []
        self.remark_ids: dict[str, str] = {}                  # 相对路径 -> 旁路文件里有备注的条目 id（写完要清掉记录）
        self.done = 0                                         # --apply 真正写了几篇

    @property
    def empty(self) -> bool:
        return not self.writes


SYMLINK = "符号链接，没跟进去"


def inside_root(root: str, full: str) -> bool:
    """full 真的在笔记库里面（顺着符号链接算到底），而且它自己不是符号链接。"""
    real_root = os.path.realpath(root)
    return not os.path.islink(full) and os.path.realpath(full).startswith(real_root + os.sep)


def feed_files(root: str, plan: Optional[Plan] = None) -> list[str]:
    """范围内的文章（相对路径），按路径排好。不顺着符号链接走：是符号链接的订阅文件夹、文章跳过，记进 plan。"""
    out = []
    for track in layout.TRACK_DIRNAMES:   # 信息/、老名信息跟进/ 哪个在用哪个（两个都在也都做）
        out += _feed_files_in(root, f"{SPARK}/{track}", plan)
    return sorted(out)


def _feed_files_in(root: str, track_rel: str, plan: Optional[Plan]) -> list[str]:
    base = mt._full(root, track_rel)
    out = []
    if not os.path.isdir(base):
        return out
    if not inside_root(root, base):
        if plan is not None:
            plan.skipped.append((track_rel, SYMLINK))
        return out
    for src in sorted(os.listdir(base)):
        folder = os.path.join(base, src)
        if src.startswith("."):
            continue
        if os.path.islink(folder):
            if plan is not None and src != clips.FEED_BRIEF_DIRNAME:
                plan.skipped.append((f"{track_rel}/{src}", SYMLINK))
            continue
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            rel = f"{track_rel}/{src}/{name}"
            if not clips.is_feed_article(rel):
                continue
            full = os.path.join(folder, name)
            if os.path.islink(full) or not inside_root(root, full):
                if plan is not None:
                    plan.skipped.append((rel, SYMLINK))
                continue
            if os.path.isfile(full):
                out.append(rel)
    return out


def _rows(root: str, src: str, plan: Plan, track_rel: str = TRACK) -> dict[str, dict]:
    """这个订阅的处理记录（只读）：文件名 -> 那一行。读不出来当没有（时间行认不出时就少一个来源）。"""
    folder = os.path.join(mt._full(root, track_rel), src)
    if not os.path.isfile(core_manifest.path(folder)):
        return {}
    try:
        rows = core_manifest.load(folder)["entries"]
    except core_manifest.ManifestCorrupt:
        plan.problems.append(f"{track_rel}/{src}/.manifest.json：读不出来，这个订阅的文章只按文件里写着的时间")
        return {}
    out = {}
    for row in rows.values():
        if isinstance(row, dict) and isinstance(row.get("relative_path"), str):
            out[row["relative_path"]] = row
    return out


def _row_ids(root: str, src: str, track_rel: str) -> dict[str, str]:
    """这个订阅的 文件名 -> 条目 id（找旁路文件里的备注用）。读不出来当没有。"""
    folder = os.path.join(mt._full(root, track_rel), src)
    try:
        rows = core_manifest.load(folder)["entries"] if os.path.isfile(core_manifest.path(folder)) else {}
    except core_manifest.ManifestCorrupt:
        return {}
    return {r["relative_path"]: eid for eid, r in rows.items()
            if isinstance(r, dict) and isinstance(r.get("relative_path"), str)}


def build(root: str) -> Plan:
    plan = Plan()
    manifests: dict[str, dict] = {}
    ids: dict[str, dict[str, str]] = {}
    for rel in feed_files(root, plan):
        track, src, name = rel.split("/")[1], rel.split("/")[2], rel.split("/")[3]
        key = f"{track}/{src}"
        if key not in manifests:
            manifests[key] = _rows(root, src, plan, f"{SPARK}/{track}")
        text = mt._read(mt._full(root, rel))
        if text is None:
            plan.skipped.append((rel, "读不出来（不是 UTF-8）"))
            continue
        new, notes = feed_migrate.convert(text, source_name=src, row=manifests[key].get(name))
        if new == text:
            kinds = [k for k, _ in notes]
            if feed_migrate.NEW_ALREADY in kinds:
                plan.already.append(rel)
            else:
                plan.skipped.append((rel, "；".join(d for _k, d in notes) or "形状不符"))
            continue
        plan.notes[rel] = notes
        bad = feed_migrate.check(text, new)
        if bad:
            plan.failed[rel] = bad
            plan.fail_text[rel] = (text, new)
            continue
        if key not in ids:
            ids[key] = _row_ids(root, src, f"{SPARK}/{track}")
        eid = ids[key].get(name)
        if eid:   # 旧写法的备注在旁路文件里：搬进文件头和正文说明行（写完再清旁路记录）
            from core import remarks
            side = remarks.peek_item_note(eid, root, key)
            if side:
                new = remarks.with_file_note(new, side)
                plan.remark_ids[rel] = eid
        plan.writes[rel] = (text, new)
        lines = feed_migrate.tidy_lines(new)
        if lines:
            plan.tidy[rel] = lines
    return plan


# ---------------------------------------------------------------- 报告

def _diff(old: str, new: str) -> list[str]:
    return mt._diff(old, new)


def _sample(lines: list[str], rel: str, old: str, new: str) -> None:
    d = _diff(old, new)
    lines.append(f"- `{rel}`")
    lines.append("")
    lines.append("```diff")
    lines += d[:SAMPLE_LINES]
    if len(d) > SAMPLE_LINES:
        lines.append(f"…（还有 {len(d) - SAMPLE_LINES} 行）")
    lines.append("```")
    lines.append("")


def render_report(plan: Plan, applied: bool = False) -> str:
    """报告（Markdown）。"""
    out: list[str] = ["# 信息文章换成剪藏写法：" + ("已改" if applied else "计划"), ""]
    reasons: dict[str, int] = {}
    ambiguous = [(rel, why) for rel, why in plan.skipped if why.startswith(feed_migrate.AMBIGUOUS)]
    linked = [rel for rel, why in plan.skipped if why == SYMLINK]
    for _rel, why in plan.skipped:
        if why != SYMLINK and not why.startswith(feed_migrate.AMBIGUOUS):
            reasons[why] = reasons.get(why, 0) + 1
    by_kind: dict[str, list[str]] = {}
    for rel, notes in sorted(plan.notes.items()):
        for kind in dict.fromkeys(k for k, _ in notes):
            by_kind.setdefault(kind, []).append(rel)
    no_link_failed = [rel for rel in plan.failed if rel in by_kind.get(feed_migrate.NO_LINK, [])]
    marked_tidy = [rel for rel, ls in plan.tidy.items() if any(m for _l, m in ls)]
    out += ["## 总数", ""]
    out.append(f"- 要改写：{len(plan.writes)} 篇" + (f"（已写 {plan.done} 篇）" if applied else ""))
    out.append(f"- 已是新格式：{len(plan.already)} 篇")
    out.append(f"- 没动（形状不符）：{sum(reasons.values())} 篇" + "".join(f"（{w} {n}）" for w, n in sorted(reasons.items())))
    out.append(f"- 核对不过、没改：{len(plan.failed)} 篇（其中没有原文链接 {len(no_link_failed)} 篇）")
    out.append(f"- 没有原文链接：{len(by_kind.get(feed_migrate.NO_LINK, []))} 篇")
    out.append(f"- 「- 原文链接：」一行带笔记、留着：{len(by_kind.get(feed_migrate.LINK_WITH_NOTES, []))} 篇")
    out.append(f"- 读后感认不准、没改：{len(ambiguous)} 篇")
    out.append(f"- 符号链接、没跟进去：{len(linked)} 个")
    out.append(f"- 时间行认不出：{len(by_kind.get(feed_migrate.TIME_UNREAD, []))} 篇")
    out.append(f"- 没有一句话（小结第一行不是整行粗体）：{len(by_kind.get(feed_migrate.NO_TLDR, []))} 篇")
    out.append(f"- 原文里有「## 」行：{len(by_kind.get(feed_migrate.ODD_HEADINGS, []))} 篇")
    out.append(f"- 手机按剪藏整理显示时受影响：{len(plan.tidy)} 篇（其中划线落在这种行上的 {len(marked_tidy)} 篇）")
    out.append("")

    if plan.failed:
        out += [f"## {CHECK_FAILED}（没改）", ""]
        for rel, bad in sorted(plan.failed.items()):
            out.append(f"- `{rel}`：" + "；".join(bad))
        out.append("")
    if no_link_failed:
        out += ["## 没有原文链接、正文后面还有笔记（没改）", "",
                "没有「[阅读原文]」那行时，clip_compose.body_of 把「## 正文」后面的全都算正文："
                "以前的划线、读后感、批注定义会被当成正文（补翻译、重写摘要时会被改掉）。这几篇先不改：", ""]
        out += [f"- `{rel}`" for rel in sorted(no_link_failed)] + [""]
    if ambiguous:
        out += ["## 读后感认不准（没改）", "",
                "原文里也有「## 读后感」「## 以前的划线」这类标题，或者正文后面有认不出的小节，"
                "分不清哪段是自己写的。这几篇先不改：", ""]
        out += [f"- `{rel}`：{why}" for rel, why in ambiguous] + [""]
    if plan.skipped:
        out += ["## 没动", ""]
        out += [f"- `{rel}`：{why}" for rel, why in plan.skipped] + [""]

    titles = {
        feed_migrate.NO_LINK: "没有原文链接（正文后面不加「[阅读原文]」）",
        feed_migrate.LINK_WITH_NOTES: "「- 原文链接：」一行带笔记（留着）",
        feed_migrate.TIME_UNREAD: "时间行认不出（文件头少写对应的时间）",
        feed_migrate.NO_TLDR: "没有一句话（文件头不写 tldr）",
        feed_migrate.ODD_HEADINGS: "原文里有「## 」行（转换后整段都算正文）",
    }
    for kind, title in titles.items():
        rels = by_kind.get(kind, [])
        if not rels:
            continue
        out += [f"## {title}", ""]
        for rel in rels:
            detail = "；".join(d for k, d in plan.notes[rel] if k == kind and d)
            out.append(f"- `{rel}`" + (f"：{detail}" if detail else ""))
        out.append("")
    if plan.tidy:
        out += ["## 手机按剪藏整理显示时受影响", "",
                "这些行在手机上当空行或小标题，不能在手机上划线、取消划线、加批注（电脑上可以）。", ""]
        for rel, ls in sorted(plan.tidy.items()):
            shown = "、".join(f"「{ln.strip()}」" + ("（带划线）" if m else "") for ln, m in ls[:5])
            out.append(f"- `{rel}`：{len(ls)} 行，{shown}")
        out.append("")

    out += ["## 前后对比（每类最多 3 篇）", ""]
    groups: list[tuple[str, list[str]]] = [(CHANGED, sorted(plan.writes))]
    groups += [(titles[k], [r for r in by_kind.get(k, []) if r in plan.writes or r in plan.fail_text])
               for k in titles]
    groups.append((CHECK_FAILED, sorted(plan.failed)))
    for title, rels in groups:
        if not rels:
            continue
        out += [f"### {title}", ""]
        for rel in rels[:SAMPLES]:
            old, new = plan.writes.get(rel) or plan.fail_text[rel]
            _sample(out, rel, old, new)
    for p in plan.problems:
        out.append(f"- 没改：{p}")
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- 执行

def _record_journal(root: str, plan: Plan) -> None:
    """改之前先把整个计划记进 Spark/剪藏/.renames.json 的 rewritten（加锁读改写，clips.update_journal）。"""
    def change(journal):
        for rel, (old, new) in plan.writes.items():
            mt.merge_rewritten(journal["rewritten"], rel, old, new)
    clips.update_journal(root, change)


def apply(root: str, plan: Plan, cable_cache: str = "") -> None:
    """先记迁移记录，再逐篇改（列计划之后又被改过的不改）。"""
    if not plan.writes:
        return
    _record_journal(root, plan)
    touched = set()
    for rel, (old, new) in plan.writes.items():
        full = mt._full(root, rel)
        if not inside_root(root, full):
            plan.problems.append(f"{rel}：是符号链接或者不在笔记库里，这篇没改")
            continue
        if mt._read(full) != old:
            plan.problems.append(f"{rel}：列计划之后被改过，这篇没改")
            continue
        _write(full, new)
        if rel in plan.remark_ids:
            from core import remarks
            remarks.take_item_note(plan.remark_ids[rel], root, "/".join(rel.split("/")[1:3]))
        touched.add(rel)
        plan.done += 1
    if cable_cache and touched:
        mt._forget_cable_shas(cable_cache, touched | {f"{CLIPS}/{clips.RENAMES_NAME}"})


def _write(full: str, text: str) -> None:
    """单独拿出来方便测中途停下。"""
    mt._write_keep_times(full, text)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="旧写法的信息文章换成剪藏写法")
    ap.add_argument("--root", required=True, help="笔记库的根目录（下面有 Spark/）")
    ap.add_argument("--report", default="", help="报告另存一份 Markdown 到这个文件")
    ap.add_argument("--cable-cache", default="", help="数据线同步的指纹缓存 cable-sha-cache.json（改过的文件从里面去掉；不给就不动）")
    ap.add_argument("--allow-running-server", action="store_true", help=f"{SERVER_PORT} 端口有人在听也照改")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="只列计划（默认）")
    mode.add_argument("--apply", action="store_true", help="照计划改")
    args = ap.parse_args(argv)
    root = os.path.abspath(os.path.expanduser(args.root))
    if not os.path.isdir(os.path.join(root, SPARK)):
        print(f"{root} 下面没有 {SPARK}/，不是笔记库", file=sys.stderr)
        return 2
    print(BEFORE_NOTE)
    print(AFTER_NOTE)
    if args.apply and not args.allow_running_server and server_running():
        print(f"{SERVER_PORT} 端口有人在听（Spark 服务开着），没改。先停掉服务；确实要改加 --allow-running-server。", file=sys.stderr)
        return 3
    if not args.apply:
        return _run(args, root)
    lock = mt._take_lock(root)
    if lock is None:
        path = os.path.join(mt._full(root, CLIPS), mt.LOCK_NAME)
        print(f"另一个迁移正在改这个笔记库，没改。锁文件：{path}。它最后一次改动 10 分钟后自动算过期；"
              f"确认没有另一个迁移在跑（比如上次被强行中断），可以删掉这个文件再跑。", file=sys.stderr)
        return 4
    try:
        n = mt.clean_tmp(root)
        if n:
            print(f"清掉了上次中断留下的临时文件 {n} 个（.md.<随机串>.tmp）")
        return _run(args, root)
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def _run(args, root: str) -> int:
    plan = build(root)
    if args.apply and not plan.empty:
        apply(root, plan, os.path.expanduser(args.cable_cache))
    text = render_report(plan, applied=args.apply)
    print(text, end="")
    if args.report:
        atomic.write_text(os.path.abspath(os.path.expanduser(args.report)), text)
        print(f"报告另存在 {args.report}")
    if args.apply:
        print("已照计划改完。" if not plan.empty else "没有要改的。")
    else:
        print("这是计划，没动文件；照着改加 --apply。")
    return 1 if plan.failed else 0


if __name__ == "__main__":
    sys.exit(main())
