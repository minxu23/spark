#!/usr/bin/env python3
"""清理笔记库里已有信息文章的页头页尾杂项（作者日期行、订阅框、Related、版权行……）。只在本机做，不联网，不调模型。

新抓的文章已经用 core/sources._trim_markdown_chrome 去掉这些杂项、整理过格式（_fix_heading_links）；
这个工具把同一套规则补用到以前抓的文章上：

- 只处理剪藏写法的信息文章（core/feed_migrate.is_new_format）：Spark/信息/<订阅>/<文件>.md。
  旧写法、总览页、子文件夹里的、点开头的都跳过。
- 正文（「## 正文」到文末「[阅读原文](…)」，core/clip_compose.body_of / replacing_body）拆成「原文块 + 跟着的译文块」组，
  在原文块上算出要去掉哪几组（规则同 _trim_markdown_chrome，并逐篇核对结果跟它一致），去掉一组时译文一起去掉。
- 要去掉的组里有笔记（划线 ==…==、脚注号 [^…]、批注定义、%% 注释），这一组留着，记进报告。
- 要去掉的原文块里有长句（6 个词以上，中文 12 个字以上），又不是已知的杂项（订阅框、强页脚标记、
  「Subscribe now」这类、开头重复的标题），这一篇记成「要人看」，不写（规则可能切到了正文）。
- 原文块跟 markdown_blocks 重新切出的块对不上的，这一篇不动，记进报告。
- 正文以外一字不动（文件头、摘要、读后感、以前的划线、阅读原文、批注定义），写前逐字核对。

安全：
- 默认只出报告。带 --apply 才写。
- --apply 必须给 --backup-dir，而且不能在笔记库里面。每篇写之前先拷备份（保持 Spark/ 以下的相对路径），
  拷失败不写这一篇。
- 备份拷完以后、原子写（core/atomic）之前再核对一次：(大小, 修改时间, inode) 和内容都跟第一次读的一样才写。
  修改时间写回原样。符号链接、没有写权限的文件跳过。
- 每个订阅拿服务端写文章时拿的同一把锁（core/manifest.manifest_lock 的锁文件），拿不到就跳过这个订阅。
  这把锁只挡住服务端写新文章；阅读页、手机同步不拿它，只靠写前核对。
- 写完调 vault_events.notify("cleanup", "edit")。单独跑的命令行进程里没有分发线程，这个通知不起作用：
  跑完要在电脑上手动触发一次同步。
- 不删文件、不改文件名、不改 .manifest.json。

用法：
  python3 tools/clean_track_articles.py --report <目录> [--vault <库>] [--subs 名1 名2 …] [--apply --backup-dir <目录>]
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from typing import Callable, Iterator, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import annotations, atomic, clip_compose, clips, feed_migrate, layout, sources  # noqa: E402
from core import manifest as core_manifest  # noqa: E402

DEFAULT_VAULT = "/Users/minxu/Documents/Obsidian/minxu"

# 用户定的「本地清理」订阅（2026-12-04）。AI Insider 到 xania.org 这 6 个之后还要补译（补译走现成的任务，不在这里）。
# DeepMind Blog、ericmigi.com：重新抓取没有收获，改走本地清理。
DEFAULT_SUBS = [
    "Anthropic Research", "MIT Technology Review AI", "The Guardian AI", "Wired AI", "derekthompson.org",
    "devblogs.microsoft.com oldnewthing", "garymarcus.substack.com", "jeffgeerling.com", "johndcook.com",
    "lcamtuf.substack.com", "matklad.github.io", "maurycyz.com", "simonwillison.net", "新智元", "机器之心",
    "AI Insider", "Anthropic News", "a16z", "overreacted.io", "timsh.org", "xania.org",
    "DeepMind Blog", "ericmigi.com",
]

LOCK_WAIT = 10.0      # 拿订阅文件夹的锁最多等这么多秒
PREVIEW = 80          # 报告里每块写前多少个字
REVIEW_PREVIEW = 120  # 「要人看」的块写前多少个字
REVIEW_WORDS = 6      # 去掉的原文块有这么多个词以上……
REVIEW_CJK = 12       # ……或者这么多个汉字以上，又不是已知杂项：要人看
_READ_ORIGINAL = "\n\n[阅读原文]("
_FOOTNOTE_REF_RE = re.compile(r"\[\^")   # 所有脚注号（[^note-N]、文章自己的 [^1]）和批注定义
_CJK_RE = re.compile(r"[一-鿿]")

# 测试用：拷完备份、原子写之前调一次（参数是文件的完整路径）。用来模拟「这时候用户改了文件」。
_before_write: Callable[[str], None] = lambda path: None


# ---------------------------------------------------------------- 一篇怎么改（只算，不碰盘）

def has_notes(text: str) -> bool:
    """这段字里有没有笔记：划线（core/annotations 的统一定义：==…== 不跨行）、任何脚注号「[^」
    （批注号、批注定义、文章自己的脚注都算，宁可多留）、Obsidian 注释「%%」。"""
    return bool(annotations.MARK_TEXT_RE.search(text) or _FOOTNOTE_REF_RE.search(text) or "%%" in text)


# 逐字认的站点杂项（2026-12-04 副本试跑时逐条看过）：DeepMind Blog 页尾的 Google 订阅框、ericmigi.com 页尾的订阅框。
# 按 _norm 以后整块相等才算，不做部分匹配。
KNOWN_CHROME = frozenset({
    "get the latest news from google in your inbox",
    "check your inbox to confirm your subscription",
    "you can also subscribe with a different email address",
    "your information will be used in accordance with googles privacy policy you may opt out at any time",
    "get updates on pebble news and products",
})
_NAV_NUM_RE = re.compile(r"^(?:chapter\s*)?\d{1,2}\s*[:：.]?\s*", re.IGNORECASE)


def _norm(t: str) -> str:
    """比较用：去掉标点和加粗号，大小写折叠，空白并成一个空格。"""
    return " ".join(re.sub(r"[^\w\s]", "", t.replace("*", "")).casefold().split())


def _is_nav_copy(plain: str, later: list[str]) -> bool:
    """页头目录里的第一项（「**01 Studying agents in the wild**」「**Chapter 01 : What we built**」）：
    去掉编号以后，正文后面有一块小标题跟它一字不差。正文里那块留着，去掉的只是目录的副本。"""
    t = _NAV_NUM_RE.sub("", plain.strip("*").strip())
    if t == plain.strip("*").strip() or not t:
        return False
    return any(_norm(t) == _norm(x) for x in later)


def needs_review(orig: str, title: str, later: tuple = ()) -> bool:
    """要去掉的这块原文像正文：6 个词以上（中文 12 个字以上），又不是已知的杂项。已知的杂项：
    订阅框（_NEWSLETTER_RE）、强页脚标记（_is_strong_mark）、「Subscribe now」这类（_JUNK_RE）、
    开头重复的标题（_same_title）、开头的日期署名行（_is_meta_line）、逐字认的站点杂项（KNOWN_CHROME）、
    页头目录的副本（_is_nav_copy；later 是这块后面各块的纯文字）。"""
    plain = sources._block_plain(orig)
    cjk = len(_CJK_RE.findall(plain))
    words = len(_CJK_RE.sub(" ", plain).split())
    if cjk < REVIEW_CJK and words < REVIEW_WORDS:
        return False
    return not (sources._same_title(plain, title) or sources._NEWSLETTER_RE.search(plain)
                or sources._is_strong_mark(plain) or sources._JUNK_RE.match(plain) or sources._is_meta_line(plain)
                or _norm(plain) in KNOWN_CHROME or _is_nav_copy(plain, list(later)))


def split_groups(body: str, pair: bool) -> list[list]:
    """[原文块, [译文块…]] 的列表。pair：外文文章，带汉字的「> 」块跟在原文块后面就是它的译文；
    译出来跟原文一字不差、没有汉字的「> 」块（「**Rust Glancer**」后面的「> **Rust Glancer**」）也算译文。
    中文文章（pair=False）里的「> 」块是原文自己的引用，各自成组。"""
    groups: list[list] = []
    for b in clip_compose.markdown_blocks(body):
        if (pair and b.startswith("> ") and groups and not groups[-1][1]
                and (_CJK_RE.search(b) or b[2:] == groups[-1][0])):
            groups[-1][1].append(b)
            continue
        groups.append([b, []])
    return groups


def drop_set(blocks: list[str], title: str) -> set[int]:
    """sources._trim_markdown_chrome（blog=True）去掉的块号。算法照抄它，调用方再核对结果一致。"""
    code = {i for i, b in enumerate(blocks) if clip_compose._is_fence(b.split("\n", 1)[0]) or "\n```" in b}
    proj = [(i, t) for i, t in ((i, sources._block_plain(b)) for i, b in enumerate(blocks)) if t and i not in code]
    if not proj:
        return set()
    kept = sources._trim_page_chrome(proj, title, blog=True)
    if not kept:
        return set()
    kept_ids = {i for i, _ in kept}
    drop = {i for i, _ in proj if i not in kept_ids}
    last = kept[-1][0]
    if last != proj[-1][0]:
        first_cut = next(i for i, _ in proj if i > last)
        tail = set(range(first_cut, len(blocks)))
        if tail & code:
            drop -= tail
        else:
            drop |= tail
    return drop


def _fix_block(orig: str, has_tr: bool) -> str:
    """一个原文块照新抓文章整理格式（_fix_heading_links）。会拆成两块而后面跟着译文的不动（拆了就对不上译文）。"""
    fixed = sources._fix_heading_links(orig)
    if not fixed.strip():
        return orig
    if has_tr and len(clip_compose.markdown_blocks(fixed)) != 1:
        return orig
    return fixed


def plan(text: str) -> dict:
    """算一篇要怎么改。返回 {status, reason?, new_text?, dropped, kept_notes, fixed}。
    status：skip（不处理，reason 写原因）、misaligned（块对不上）、same（没有要改的）、
    review（要去掉的块像正文，要人看，review 列出这些块）、change（new_text 是改好的全文）。"""
    out = {"status": "skip", "dropped": [], "kept_notes": [], "fixed": 0, "review": []}
    if "\r" in text:
        return dict(out, reason="文件里有 \\r（CRLF）")
    if not feed_migrate.is_new_format(text):
        return dict(out, reason="旧写法")
    head = text.find("## 正文\n\n")
    if head < 0:
        return dict(out, reason="没有「## 正文」后接空行")
    start = head + len("## 正文\n\n")
    end = text.rfind(_READ_ORIGINAL, start)
    if end < 0:
        return dict(out, reason="正文后面没有「[阅读原文](…)」，分不清正文到哪儿")
    body = clip_compose.body_of(text)
    if text[start:end] != body:
        return dict(out, reason="正文两头有多余的空白，跟 body_of 对不上")
    if re.search(r"(?m)^## (读后感|以前的划线)[ \t]*$", body) or re.search(r"(?m)^\[\^note-\d+\]:", body):
        return dict(out, reason="正文里有读后感、以前的划线或批注定义，分不清正文到哪儿")
    if not body.strip():
        return dict(out, status="same")

    title = clips.frontmatter(text).get("title") or ""
    pair = clip_compose.cjk_share(clip_compose.without_translation(body)) < 0.1
    groups = split_groups(body, pair)
    origs = [g[0] for g in groups]
    orig_md = "\n\n".join(origs)
    blocks = clip_compose.markdown_blocks(orig_md)
    if len(blocks) != len(groups) or any(a != b for a, b in zip(blocks, origs)):
        return dict(out, status="misaligned", reason=f"原文 {len(groups)} 块，重新切出 {len(blocks)} 块")

    drop = drop_set(blocks, title)
    # 核对：去掉这些块、整理格式以后，跟新抓文章的那套（_trim_markdown_chrome）结果一样
    mine = sources._fix_heading_links("\n\n".join(b for i, b in enumerate(blocks) if i not in drop))
    if drop and mine != sources._trim_markdown_chrome(orig_md, title, blog=True):
        return dict(out, reason="算出的去掉范围跟 _trim_markdown_chrome 不一致")

    dropped, kept_notes = [], []
    for i in sorted(drop):
        g = groups[i]
        item = {"i": i, "text": g[0][:PREVIEW], "translated": bool(g[1])}
        if has_notes(g[0] + "\n\n" + "\n\n".join(g[1])):
            kept_notes.append(item)
        else:
            dropped.append(item)
    drop_ids = {d["i"] for d in dropped}
    plains = [sources._block_plain(o) for o in origs]
    review = [{"i": i, "text": groups[i][0][:REVIEW_PREVIEW]} for i in sorted(drop_ids)
              if needs_review(groups[i][0], title, tuple(plains[j] for j in range(i + 1, len(plains))
                                                         if j not in drop_ids))]
    if review:
        return dict(out, status="review", review=review, dropped=dropped, kept_notes=kept_notes,
                    reason="要去掉的块里有像正文的长句")

    parts: list[str] = []
    fixed = 0
    for i, (orig, trs) in enumerate(groups):
        if i in drop_ids:
            continue
        new = orig
        if not has_notes(orig + "\n\n" + "\n\n".join(trs)):
            new = _fix_block(orig, bool(trs))
        if new != orig:
            fixed += 1
        parts.append(new)
        parts += trs
    out.update(dropped=dropped, kept_notes=kept_notes, fixed=fixed)
    if not drop_ids and not fixed:
        return dict(out, status="same")
    new_body = "\n\n".join(parts)
    new_text = clip_compose.replacing_body(text, new_body)
    # 正文以外一字不动：前面到「## 正文」后的空行、后面从「[阅读原文]」起，逐字核对
    if (new_text[:start] != text[:start] or new_text[start + len(new_body):] != text[end:]
            or new_text[start:start + len(new_body)] != new_body):
        return dict(out, status="skip", reason="改完以后正文以外的部分变了，不写")
    return dict(out, status="change", new_text=new_text)


# ---------------------------------------------------------------- 锁

@contextlib.contextmanager
def folder_lock(folder: str, locks_dir: Optional[str] = None, wait: float = LOCK_WAIT) -> Iterator[bool]:
    """拿订阅文件夹的锁：跟服务端写文章、记处理记录时（core/manifest.manifest_lock）是同一个锁文件。
    manifest_lock 会一直等；这里只等 wait 秒，拿不到 yield False（调用方跳过这个订阅）。"""
    path = core_manifest._lock_file(core_manifest.lock_key(folder), locks_dir)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    got = False
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN) or time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
        yield got
    finally:
        if got:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------- 跑一遍

def _backup(src: str, dest: str, data: bytes) -> Optional[str]:
    """拷一份备份并读回来核对。成功返回 None，失败返回原因。"""
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest):
            return f"备份位置已经有文件：{dest}"
        shutil.copy2(src, dest)
        with open(dest, "rb") as f:
            if f.read() != data:
                return "备份读回来跟原文件不一样"
    except OSError as e:
        return f"拷备份失败：{e}"
    return None


def run(vault: str, subs: list[str], *, apply: bool = False, backup_dir: Optional[str] = None,
        locks_dir: Optional[str] = None, lock_wait: float = LOCK_WAIT) -> dict:
    spark = os.path.join(vault, "Spark")
    track = layout.track_dirname(spark)
    root = os.path.join(spark, track)
    if apply:
        if not backup_dir:
            raise ValueError("--apply 必须给 --backup-dir")
        b, v = os.path.realpath(backup_dir), os.path.realpath(vault)
        if b == v or b.startswith(v.rstrip(os.sep) + os.sep):
            raise ValueError(f"备份目录不能在笔记库里面：{backup_dir}")
    rep: dict = {"vault": vault, "apply": apply, "backup_dir": backup_dir if apply else None,
                 "started": datetime.now().astimezone().isoformat(timespec="seconds"), "subs": []}
    wrote_any = False
    for sub in subs:
        s = {"name": sub, "articles": 0, "changed": 0, "dropped_blocks": 0, "fixed_blocks": 0, "written": 0,
             "files": [], "kept_notes": [], "misaligned": [], "review": [], "skipped": [], "write_failed": [],
             "attr_failed": []}
        rep["subs"].append(s)
        folder = os.path.join(root, sub)
        if not os.path.isdir(folder):
            s["error"] = "订阅文件夹不在"
            continue
        with folder_lock(folder, locks_dir, lock_wait) as got:
            if not got:
                s["error"] = f"{lock_wait:g} 秒内拿不到订阅文件夹的锁（可能正在检查这个订阅），整个订阅跳过"
                continue
            for fn in sorted(os.listdir(folder)):
                full = os.path.join(folder, fn)
                rel = f"{track}/{sub}/{fn}"
                if os.path.isdir(full):
                    n = sum(1 for _dp, _ds, fs in os.walk(full) for f in fs if f.endswith(".md"))
                    if n and not fn.startswith("."):
                        s["skipped"].append({"file": fn + "/", "reason": f"子文件夹（里面 {n} 篇 .md）"})
                    continue
                if not fn.endswith(".md"):
                    continue
                if not layout.is_track_article(rel):
                    s["skipped"].append({"file": fn, "reason": "总览页" if fn == sub + ".md" else "点开头的文件"})
                    continue
                if os.path.islink(full):
                    s["skipped"].append({"file": fn, "reason": "符号链接"})
                    continue
                if not os.access(full, os.W_OK):
                    s["skipped"].append({"file": fn, "reason": "没有写权限"})
                    continue
                st = os.stat(full)
                with open(full, "rb") as f:
                    data = f.read()
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    s["skipped"].append({"file": fn, "reason": "不是 UTF-8"})
                    continue
                p = plan(text)
                if p["status"] == "skip":
                    s["skipped"].append({"file": fn, "reason": p["reason"]})
                    continue
                s["articles"] += 1
                if p["kept_notes"]:
                    s["kept_notes"].append({"file": fn, "groups": p["kept_notes"]})
                if p["status"] == "misaligned":
                    s["misaligned"].append({"file": fn, "reason": p["reason"]})
                    continue
                if p["status"] == "review":
                    s["review"].append({"file": fn, "blocks": p["review"]})
                    continue
                if p["status"] != "change":
                    continue
                s["changed"] += 1
                s["dropped_blocks"] += len(p["dropped"])
                s["fixed_blocks"] += p["fixed"]
                s["files"].append({"file": fn, "dropped": p["dropped"], "fixed": p["fixed"]})
                if not apply:
                    continue
                how, why = _write(full, rel, data, st, p["new_text"], backup_dir)
                if how == "failed":
                    s["write_failed"].append({"file": fn, "reason": why})
                    continue
                s["written"] += 1
                wrote_any = True
                if how == "attr":
                    s["attr_failed"].append({"file": fn, "reason": f"已写，属性没写回：{why}"})
    if wrote_any:
        from core import vault_events
        # 单独跑的命令行进程里没有分发线程，这个通知不起作用（main 结尾提醒手动同步）
        vault_events.notify("cleanup", "edit")
    rep["finished"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return rep


def _write(full: str, rel: str, data: bytes, st: os.stat_result, new_text: str,
           backup_dir: str) -> tuple[str, Optional[str]]:
    """写一篇：拷备份 → 核对文件没变 → 原子写 → 写回权限和修改时间。
    返回 ("ok", None)、("failed", 没写的原因) 或 ("attr", 已写但权限或修改时间没写回的原因)。"""
    why = _backup(full, os.path.join(backup_dir, rel), data)
    if why:
        return "failed", why + "，没写"
    _before_write(full)
    try:
        now_st = os.stat(full)
        with open(full, "rb") as f:
            now = f.read()
    except OSError as e:
        return "failed", f"写前核对失败：{e}"
    if (now_st.st_size, now_st.st_mtime_ns, now_st.st_ino) != (st.st_size, st.st_mtime_ns, st.st_ino) or now != data:
        return "failed", "写前核对，文件跟算的时候不一样（可能正在编辑或刚同步），没写"
    try:
        atomic.write_text(full, new_text)
    except OSError as e:
        return "failed", f"写文件失败：{e}"
    try:
        os.chmod(full, st.st_mode & 0o7777)
        os.utime(full, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError as e:
        return "attr", str(e)
    return "ok", None


# ---------------------------------------------------------------- 报告

def report_markdown(rep: dict) -> str:
    L = [f"# 信息文章清理报告（{'已写入' if rep['apply'] else '只出报告，没写文件'}）", "",
         f"- 笔记库：{rep['vault']}", f"- 开始：{rep['started']}", f"- 结束：{rep['finished']}"]
    if rep["apply"]:
        L.append(f"- 备份：{rep['backup_dir']}")
    L += ["", "| 订阅 | 剪藏写法篇数 | 要改的篇数 | 已写 | 去掉的块 | 整理格式的块 | 笔记留下的组 | 对不上 | 要人看 | 跳过 | 没写成 |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    tot = [0] * 10
    review_all = [(s["name"], r) for s in rep["subs"] for r in s["review"]]
    for s in rep["subs"]:
        row = [s["articles"], s["changed"], s["written"], s["dropped_blocks"], s["fixed_blocks"],
               sum(len(k["groups"]) for k in s["kept_notes"]), len(s["misaligned"]), len(s["review"]), len(s["skipped"]),
               len(s["write_failed"])]
        tot = [a + b for a, b in zip(tot, row)]
        name = s["name"] + (f"（{s['error']}）" if s.get("error") else "")
        L.append("| " + " | ".join([name] + [str(x) for x in row]) + " |")
    L.append("| 合计 | " + " | ".join(str(x) for x in tot) + " |")
    if review_all:
        L += ["", "## 要人看", "", "这几篇里有要去掉的块像正文（长句，又不是已知的杂项），整篇没写。块写前 120 字。", ""]
        for name, r in review_all:
            L.append(f"- {name} / {r['file']}")
            L += [f"    - 第 {b['i']} 块：`{b['text'].replace(chr(10), ' ').replace('`', '')}`" for b in r["blocks"]]
    for s in rep["subs"]:
        if not (s["files"] or s["kept_notes"] or s["misaligned"] or s["review"] or s["skipped"] or s["write_failed"]
                or s["attr_failed"] or s.get("error")):
            continue
        L += ["", f"## {s['name']}", ""]
        if s.get("error"):
            L += [f"- {s['error']}", ""]
        for f in s["files"]:
            L.append(f"- {f['file']}" + (f"（整理格式 {f['fixed']} 块）" if f["fixed"] else ""))
            for d in f["dropped"]:
                L.append(f"    - 去掉第 {d['i']} 块{'（连译文）' if d['translated'] else ''}："
                         f"`{d['text'].replace(chr(10), ' ').replace('`', '')}`")
        if s["kept_notes"]:
            L += ["", "**有笔记、留着没去掉的组**", ""]
            for k in s["kept_notes"]:
                for g in k["groups"]:
                    L.append(f"- {k['file']} 第 {g['i']} 块：`{g['text'].replace(chr(10), ' ').replace('`', '')}`")
        if s["review"]:
            L += ["", "**要人看**：" + "、".join(r["file"] for r in s["review"]) + "（见文首「要人看」一节）"]
        for title, key in (("块对不上、没动的篇", "misaligned"), ("跳过的", "skipped"), ("没写成的", "write_failed"),
                           ("已写、属性没写回的", "attr_failed")):
            if s[key]:
                L += ["", f"**{title}**", ""]
                L += [f"- {x['file']}：{x['reason']}" for x in s[key]]
    return "\n".join(L) + "\n"


def write_reports(rep: dict, folder: str) -> tuple[str, str]:
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = os.path.join(folder, f"信息清理报告-{stamp}{'-apply' if rep['apply'] else ''}")
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write(report_markdown(rep))
    return base + ".md", base + ".json"


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="清理信息文章的页头页尾杂项（默认只出报告）")
    ap.add_argument("--vault", default=DEFAULT_VAULT, help="笔记库根目录（里面有 Spark/）")
    ap.add_argument("--subs", nargs="+", default=None, help="订阅名；不给就用工具里的默认名单（23 个）")
    ap.add_argument("--report", required=True, help="报告（Markdown 和 JSON）放在哪个目录")
    ap.add_argument("--apply", action="store_true", help="真的写文件；不带只出报告")
    ap.add_argument("--backup-dir", default=None, help="备份放在哪（带 --apply 时必须给，不能在笔记库里面）")
    ap.add_argument("--locks-dir", default=None, help="锁文件目录；不给跟服务端一样（Spark 设置目录下的 locks/）")
    ap.add_argument("--lock-wait", type=float, default=LOCK_WAIT, help="每个订阅等锁最多几秒")
    a = ap.parse_args(argv)
    if a.apply and not a.backup_dir:
        ap.error("--apply 必须给 --backup-dir")
    try:
        rep = run(a.vault, a.subs or DEFAULT_SUBS, apply=a.apply, backup_dir=a.backup_dir, locks_dir=a.locks_dir,
                  lock_wait=a.lock_wait)
    except ValueError as e:
        ap.error(str(e))
    md, js = write_reports(rep, a.report)
    n = sum(s["changed"] for s in rep["subs"])
    w = sum(s["written"] for s in rep["subs"])
    print(f"要改 {n} 篇，已写 {w} 篇。报告：{md}  {js}")
    r = sum(len(s["review"]) for s in rep["subs"])
    if r:
        print(f"要人看 {r} 篇（没写），见报告「要人看」一节。")
    if rep["apply"]:
        print(f"备份：{rep['backup_dir']}")
        if w:
            print("跑完要在电脑上手动触发一次同步（这个进程里的同步通知不起作用）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
