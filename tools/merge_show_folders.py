"""
把几个节目文件夹并进一个节目文件夹（一次性的整理工具）。默认只出计划（--dry-run），加 --apply 才动手。

    python3 tools/merge_show_folders.py --target "YC Paper Club" \\
        --source "Paper Club" --source "AI Safety Fact vs. Fiction YC Paper Club" ... [--apply]
        [--vault <笔记库根目录>] [--subscription <订阅 id> ...] [--keep <条目 id>=<文件夹>] [--json]

文件夹名都相对笔记库的 Spark/。每个来源文件夹必须是节目（content_type 为 series）的处理记录。
来源文件夹已经不在了（上一次已经并过、移进了废纸篓）：记一条注意，跳过它，别的照做（可以重跑）。

同一条内容（条目 id 相同，或者 YouTube 链接指向同一个视频）在几处都有时只留一份。比较顺序：
处理成了（ok）> 记着的文件都在 > 有小结 > 有单集笔记 > 文件里有用户写的东西（划线、批注、读后感、
文件头的 starred/later/pinned）> 已经在目标里 > 最后写的时间新。--keep 可以按条目指定留哪个文件夹的那份。

不能动手的情况（计划里列成 blocker，--apply 整个不做）：撞名（目标里同名文件内容不同）；要扔的副本里有用户写的东西；
留下的那份文件不全；处理记录里的路径跑出了它的文件夹；要替掉目标里已有的那份；
有订阅的文件夹落在来源里、又没用 --subscription 指明要改它。

--apply 做的事（顺序就是下面的顺序）：
1. 问 Spark 服务（127.0.0.1:8760/api/activity）：连不上（ConnectionRefused）算服务没开；超时、出错、回答不对都不动手；
   有任务在跑、在同步、在跑手机任务也不动手。
2. 拿着目标和每个来源的处理记录锁（core/manifest.manifest_lock），再问一次服务，再算一遍计划。
3. 下面几步每做一步记一笔；中途出错就倒着撤回已经做的（文件挪回去、改过的文件写回原文、处理记录写回原文、
   订阅改回原来的文件夹、废纸篓里的文件夹挪回来），再报错：
   a. 搬文件：留下的那份的文字记录、整理稿、英文整理稿、单集笔记，来源 logs/ 的任务日志，留下的条目的字幕缓存。
      上一次中途停下、文件已经在目标里（来源里没有了）的，当成已经搬过。
   b. 单集笔记文件头「节目: "[[来源]]"」改成目标的名字（搬过来的，和目标里本来就写着来源名字的）。
   c. 目标处理记录加上新的行（core/manifest.update；编号接在后面）。节目总结、主题分组、summary_merged_ids 不动：
      新并进来的期数下次节目更新时会并进节目总结（pipeline._run_new_rows）。
   d. --subscription 指明的订阅：文件夹改成目标（在订阅列表自己的锁里改）。
   e. 来源文件夹整个移进 macOS 废纸篓（core/remote_tasks._to_trash），不永久删除。
4. 放开锁以后收尾（出错不撤回，重跑同一条命令会补做）：
   Spark/.tags.json 里来源文件的标签并到留下那份的文件上（取并集）；不调模型重写节目主页（pipeline.refresh_series_outputs）；
   不调模型重算相关推荐（core/related_store.refresh，--skip-related 跳过）。
全文索引（~/.spark/search-index.sqlite）由服务下次刷新时自己补上新路径、去掉没了的路径，这里不碰。

计划里还列出：笔记库里别的文档指向来源文件夹的链接（会断的、本来就断了的、只提文件夹的、按文件名还能打开的），
以及 .tags.json、.related.json、阅读记录、全文索引里按路径记着的条数。这些只报告，链接不改。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack
from typing import Callable, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core import atomic, manifest as core_manifest, vault  # noqa: E402

PATH_KEYS = core_manifest.PATH_KEYS
SERVER_PORT = 8760
SERVER_ACTIVITY = f"http://127.0.0.1:{SERVER_PORT}/api/activity"
LINK_EXTS = (".md", ".canvas", ".base", ".html")
_YT_ID = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/)([\w-]{11})")
_MARK = re.compile(r"(?<!=)==[^=\n](?:=?[^=\n])*==(?!=)")
_NOTE_DEF = re.compile(r"(?m)^\[\^note-\d+\]:")
_FLAG = re.compile(r"^(starred|later|pinned):[ \t]*(.*)$")
_LINK_END = re.compile(r"[)>|\]\"\n#?]")
_WIKI = re.compile(r"\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]")


class MergeError(RuntimeError):
    pass


# ---------------------------------------------------------------- 小工具

def video_key(row: dict) -> str:
    """同一条内容的认法：YouTube 链接里的视频 id；没有链接就用条目 id。"""
    entry = row.get("entry") if isinstance(row.get("entry"), dict) else {}
    m = _YT_ID.search(str(entry.get("url") or ""))
    return m.group(1) if m else str(entry.get("id") or "")


def _front(text: str) -> list[str]:
    if not text.startswith("---\n"):
        return []
    end = text.find("\n---", 4)
    return text[4:end].split("\n") if end > 0 else []


def user_marks(text: str) -> int:
    """用户在文件里写的东西：划线、批注、读后感各算一处，文件头的 starred/later/pinned（有值、不是 false）各算一处。"""
    flags = 0
    for line in _front(text):
        m = _FLAG.match(line)
        if m and m.group(2).strip().strip("\"'").lower() not in ("", "false", "null", "no", "0"):
            flags += 1
    return len(_MARK.findall(text)) + len(_NOTE_DEF.findall(text)) + (1 if "\n## 读后感" in text else 0) + flags


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def row_files(row: dict) -> list[str]:
    return [row[k] for k in PATH_KEYS if isinstance(row.get(k), str) and row.get(k)]


def inside(base: str, rel: str) -> bool:
    """rel 接在 base 后面、解开符号链接以后还在 base 里面（不能是 base 自己）。"""
    b = os.path.realpath(base)
    full = os.path.realpath(os.path.join(base, rel))
    return full != b and os.path.commonpath([b, full]) == b


def _show_header(text: str) -> str:
    """单集笔记文件头里「节目:」的值（[[节目名]]）；没有就是空串。"""
    for line in _front(text):
        if line.startswith("节目: "):
            try:
                value = json.loads(line[len("节目: "):])
            except ValueError:
                return ""
            return value if isinstance(value, str) else ""
    return ""


def _same_file(a: str, b: str) -> bool:
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


def read_subscriptions() -> list[dict]:
    """订阅列表，只读：直接读文件，不拿锁、不迁移旧写法（不写任何东西）。读不出来当没有。"""
    from core import paths, subscriptions_store
    path = subscriptions_store.STORE_PATH or paths.resolve("subscriptions")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return [it for it in data if isinstance(it, dict)] if isinstance(data, list) else []


# ---------------------------------------------------------------- 计划

def _locate(folder: str, alt: Optional[str], rel: str) -> Optional[str]:
    """文件现在在哪：先找自己的文件夹，再找 alt（上一次中途停下、已经搬进目标的）。都没有是 None。"""
    for base in (folder, alt):
        if base and os.path.isfile(os.path.join(base, rel)):
            return os.path.join(base, rel)
    return None


def quality(folder: str, row: dict, alt: Optional[str] = None) -> dict:
    files = row_files(row)
    escaped = [f for f in files if not inside(folder, f)]
    found = {f: _locate(folder, alt, f) for f in files if f not in escaped}
    summary = row.get("summary") if isinstance(row.get("summary"), dict) else {}
    note = row.get("note_relative_path")
    return {
        "ok": row.get("ok") is True,
        "files_ok": bool(files) and not escaped and all(found.values()),
        "summary": bool((summary.get("tldr") or summary.get("body") or "").strip())
        and "摘要生成失败" not in (summary.get("body") or ""),
        "note": bool(note) and bool(found.get(note)),
        "marks": sum(user_marks(_read(p)) for p in found.values() if p),
        "escaped": escaped,
    }


def _sort_key(c: dict) -> tuple:
    q = c["quality"]
    return (q["ok"], q["files_ok"], q["summary"], q["note"], q["marks"] > 0, c["is_target"],
            str(c["row"].get("updated_at") or ""))


def build_plan(spark_dir: str, target: str, sources: list[str], keep: Optional[dict] = None,
               subscriptions: Optional[list[dict]] = None, cover: tuple = ()) -> dict:
    """只读：算出要并哪些行、搬哪些文件、扔哪些副本、哪里会撞名、哪些订阅要改。target、sources 相对 Spark/。
    subscriptions：订阅列表（不给就只读地读一遍）；cover：--subscription 指明要改的订阅 id。"""
    keep = keep or {}
    tdir = os.path.join(spark_dir, target)
    if not os.path.isfile(core_manifest.path(tdir)):
        raise MergeError(f"目标文件夹没有处理记录：{target}")
    if target in sources or len(set(sources)) != len(sources):
        raise MergeError("来源里有重复的文件夹，或者把目标也当成了来源")
    tman = core_manifest.load(tdir)
    if tman.get("content_type") not in (None, "series"):
        raise MergeError(f"目标不是节目文件夹：{target}")
    folders = {target: (tdir, tman)}
    blockers: list[str] = []
    warnings: list[str] = []
    gone: list[str] = []
    for s in sources:
        sdir = os.path.join(spark_dir, s)
        if not os.path.lexists(sdir):
            gone.append(s)
            warnings.append(f"{s} 已经不在了（可能上一次已经并过），跳过")
            continue
        if not os.path.isfile(core_manifest.path(sdir)):
            raise MergeError(f"来源文件夹没有处理记录：{s}")
        sman = core_manifest.load(sdir)
        if sman.get("content_type") != "series":
            raise MergeError(f"来源不是节目文件夹：{s}")
        if sman.get("topic_plan"):
            warnings.append(f"{s} 有输出计划（topic_plan），不并过去")
        folders[s] = (sdir, sman)
    present = [s for s in sources if s not in gone]

    # 每条内容一组：目标的行按条目 id；来源的行条目 id 在目标里就归那一组，不然按视频 id 归（来源之间也合并）
    key_map = {video_key(r): eid for eid, r in tman["entries"].items() if isinstance(r, dict)}
    groups: dict[str, list[dict]] = {}
    for name, (fdir, man) in folders.items():
        for eid, row in man["entries"].items():
            if not isinstance(row, dict) or core_manifest.is_reserved(row):
                continue
            if name == target or eid in tman["entries"]:
                gid = eid
            else:
                gid = key_map.setdefault(video_key(row), eid)
            alt = tdir if (name != target and gid not in tman["entries"]) else None
            q = quality(fdir, row, alt)
            for f in q["escaped"]:
                blockers.append(f"{name} 里条目 {eid} 的路径跑出了文件夹：{f}")
            groups.setdefault(gid, []).append({"folder": name, "id": eid, "row": row, "is_target": name == target,
                                               "quality": q})

    entries = []
    per_source = {s: {"rows": 0, "new": 0, "duplicate": 0, "kept": 0, "moves": 0, "collisions": 0}
                  for s in present}
    moves: list[dict] = []
    tag_map: dict[str, str] = {}
    dst_taken: dict[str, str] = {}
    for gid, cands in sorted(groups.items()):
        cands.sort(key=_sort_key, reverse=True)
        if gid in keep:
            forced = [c for c in cands if c["folder"] == keep[gid]]
            if not forced:
                raise MergeError(f"--keep {gid}={keep[gid]}：这个文件夹里没有这一条")
            cands.remove(forced[0])
            cands.insert(0, forced[0])
        win = cands[0]
        in_target = any(c["is_target"] for c in cands)
        for c in cands:
            if not c["is_target"]:
                st = per_source[c["folder"]]
                st["rows"] += 1
                st["duplicate" if in_target else "new"] += 1
        item = {"id": gid, "title": (win["row"].get("entry") or {}).get("title") or gid,
                "in_target": in_target, "keep": win["folder"], "keep_id": win["id"],
                "candidates": [{"folder": c["folder"], "id": c["id"],
                                **{k: v for k, v in c["quality"].items() if k != "escaped"},
                                "updated_at": c["row"].get("updated_at")} for c in cands],
                "why": _why(win, cands)}
        entries.append(item)
        # 来源文件的标签并到留下那份的同一种文件上（没有同一种就并到它的主文件）
        win_files = {k: win["row"][k] for k in PATH_KEYS if isinstance(win["row"].get(k), str) and win["row"].get(k)}
        main = win_files.get("note_relative_path") or win_files.get("speech_relative_path") or \
            win_files.get("relative_path")
        for c in cands:
            if c["is_target"]:
                continue
            for k in PATH_KEYS:
                rel = c["row"].get(k)
                to = win_files.get(k) or main
                if isinstance(rel, str) and rel and to:
                    tag_map[f"{c['folder']}/{rel}"] = f"{target}/{to}"
        for c in cands[1:]:
            if c["quality"]["marks"]:
                blockers.append(f"{c['folder']} 里「{item['title']}」的副本有 {c['quality']['marks']} 处用户写的东西"
                                "（划线/批注/读后感/星标/稍后再读），并的时候会进废纸篓；先手动挪到留下的那份")
        if win["is_target"]:
            continue
        if in_target:
            blockers.append(f"「{item['title']}」要换成 {win['folder']} 的那份，会替掉目标里已有的文件；这种情况要人工处理")
            continue
        per_source[win["folder"]]["kept"] += 1
        if not win["quality"]["files_ok"]:
            blockers.append(f"{win['folder']} 里「{item['title']}」记着的文件不全")
        sdir = folders[win["folder"]][0]
        for rel in row_files(win["row"]):
            if not inside(sdir, rel):
                continue   # 上面已经记成 blocker
            if not inside(tdir, rel):
                blockers.append(f"{target} 里放 {rel} 会跑出文件夹（目标里有同名的符号链接？）")
                continue
            move = {"from": f"{win['folder']}/{rel}", "to": f"{target}/{rel}", "kind": "file", "state": "move"}
            src, dst = os.path.join(sdir, rel), os.path.join(tdir, rel)
            if not os.path.isfile(src):
                move["state"] = "already" if os.path.isfile(dst) else "missing"
            elif os.path.exists(dst):
                move["state"] = "same" if _same_file(src, dst) else "collision"
            if rel in dst_taken and dst_taken[rel] != win["folder"]:
                move["state"] = "collision"
            dst_taken[rel] = win["folder"]
            if move["state"] == "collision":
                per_source[win["folder"]]["collisions"] += 1
                blockers.append(f"撞名：{move['to']} 已经有了，内容不同")
            per_source[win["folder"]]["moves"] += 1
            moves.append(move)
        # 字幕缓存：留下的那份优先，别的副本的也行；目标里没有才搬
        taken_cache: set[str] = set()
        for c in cands:
            cache = os.path.join(folders[c["folder"]][0], ".cache", "subtitles")
            for name in sorted(os.listdir(cache)) if os.path.isdir(cache) else []:
                if (name.split(".", 1)[0] == c["id"] and name not in taken_cache
                        and not os.path.exists(os.path.join(tdir, ".cache", "subtitles", name))):
                    taken_cache.add(name)
                    moves.append({"from": f"{c['folder']}/.cache/subtitles/{name}",
                                  "to": f"{target}/.cache/subtitles/{name}", "kind": "cache", "state": "move"})
    # 任务日志：名字里带任务 id，撞名的不搬
    for s in present:
        logs = os.path.join(folders[s][0], "logs")
        for name in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
            if os.path.isfile(os.path.join(logs, name)) and not os.path.exists(os.path.join(tdir, "logs", name)):
                moves.append({"from": f"{s}/logs/{name}", "to": f"{target}/logs/{name}", "kind": "log", "state": "move"})

    # 单集笔记文件头「节目: "[[来源]]"」：搬过来的那几篇，和目标里本来就写着来源名字的（以前改过文件夹名留下的）
    target_show = os.path.basename(target.rstrip("/"))
    source_links = {f"[[{os.path.basename(s.rstrip('/'))}]]" for s in sources}
    note_fixes = []
    for e in entries:
        fdir, man = folders[e["keep"]]
        row = man["entries"][e["keep_id"]]
        note = row.get("note_relative_path")
        if not note or (e["keep"] != target and e["in_target"]) or not inside(fdir, note):
            continue
        at = _locate(fdir, tdir if e["keep"] != target else None, note)
        header = _show_header(_read(at)) if at else ""
        if header in source_links:
            note_fixes.append({"path": f"{target}/{note}", "from": header, "to": f"[[{target_show}]]"})

    # 订阅：文件夹落在任一来源里的，要么用 --subscription 指明一起改，要么不能动手
    subs = read_subscriptions() if subscriptions is None else subscriptions
    src_real = [os.path.realpath(os.path.join(spark_dir, s)) for s in sources]
    hits = []
    for sub in subs:
        folder = sub.get("folder")
        if not isinstance(folder, str) or not folder:
            continue
        real = os.path.realpath(folder)
        if any(real == r or real.startswith(r + os.sep) for r in src_real):
            hits.append({"id": sub.get("id"), "name": sub.get("name"), "folder": folder})
    for h in hits:
        if h["id"] not in cover:
            blockers.append(f"订阅「{h['name']}」（{h['id']}）的文件夹是 {h['folder']}，在来源里；"
                            f"加 --subscription {h['id']} 一起改到目标，不然以后还会写回那里")
    known = {sub.get("id") for sub in subs}
    for sid in cover:
        if sid not in known:
            blockers.append(f"没有这条订阅：{sid}")

    return {"target": target, "sources": present, "gone": gone, "entries": entries, "per_source": per_source,
            "moves": moves, "note_fixes": note_fixes, "tag_map": tag_map, "subscriptions": hits,
            "cover": list(cover), "blockers": blockers, "warnings": warnings,
            "trash": list(present), "after_count": len(entries), "target_count": len(tman["entries"])}


def _why(win: dict, cands: list[dict]) -> str:
    if len(cands) == 1:
        return "只有这一份"
    labels = {"ok": "处理成了", "files_ok": "文件都在", "summary": "有小结", "note": "有笔记"}
    head = "、".join(v for k, v in labels.items() if win["quality"][k]) or "都不全"
    a, b = _sort_key(win), _sort_key(cands[1])
    if a[:5] != b[:5]:
        return f"{head}；比别的副本全"
    if a[5] != b[5]:
        return f"{head}；跟别的副本一样全，已经在目标里（节目总结、主题分组记着它）"
    return f"{head}；跟别的副本一样全，取最后写的那份（{win['row'].get('updated_at')}）"


# ---------------------------------------------------------------- 链接和索引（只读）

def _boundary_ok(text: str, i: int) -> bool:
    """文件夹名前面不能紧挨着别的字（「YC Paper Club/」里的「Paper Club/」不算）。"""
    if i == 0:
        return True
    prev = text[i - 1]
    if prev.isalnum() or prev in "_.-":
        return False
    if prev == " ":
        return i < 2 or not (text[i - 2].isalnum() or text[i - 2] in "_.-")
    return True


def scan_links(vault_root: str, spark_dir: str, plan: dict) -> dict:
    """笔记库里别的文档（不算来源文件夹自己、点开头的文件夹）指向来源文件夹的链接。
    path：写了来源文件夹路径的（Markdown 链接、obsidian:// 链接、表格里的路径）；
    wiki：[[文件名]]，按文件名找（并完以后目标里有同名文件就还能打开）。"""
    sources = plan["sources"]
    target = plan["target"]
    moved = {m["from"]: m["to"] for m in plan["moves"] if m["kind"] == "file"}
    target_dir = os.path.join(spark_dir, target)
    after_stems = set()
    for here, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        after_stems.update(os.path.splitext(f)[0] for f in files)
    after_stems.update(os.path.splitext(os.path.basename(t))[0] for t in moved.values())
    source_stems: dict[str, str] = {}
    for s in sources:
        for here, dirs, files in os.walk(os.path.join(spark_dir, s)):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.endswith(".md"):
                    source_stems.setdefault(os.path.splitext(f)[0], s)
    skip = {os.path.realpath(os.path.join(spark_dir, s)) for s in sources}
    out = {s: {"breaks": 0, "already_broken": 0, "folder_mention": 0, "still_resolves": 0, "samples": []}
           for s in sources}
    needles = {s: {s + "/", urllib.parse.quote(s) + "/"} for s in sources}
    for here, dirs, files in os.walk(vault_root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and os.path.realpath(os.path.join(here, d)) not in skip]
        for f in files:
            if not f.endswith(LINK_EXTS):
                continue
            full = os.path.join(here, f)
            text = _read(full)
            if not text:
                continue
            doc = os.path.relpath(full, vault_root)
            for s in sources:
                for needle in needles[s]:
                    start = 0
                    while (i := text.find(needle, start)) >= 0:
                        start = i + len(needle)
                        if not _boundary_ok(text, i):
                            continue
                        end = _LINK_END.search(text, start)
                        rest = urllib.parse.unquote(text[start:end.start() if end else len(text)]).strip()
                        rel = f"{s}/{rest}".rstrip("/")
                        full_rel = os.path.join(spark_dir, rel)
                        if os.path.isdir(full_rel):
                            kind = "folder_mention"   # 只写了文件夹（报告里的来源表），不是指向一篇
                        elif os.path.isfile(full_rel) or os.path.isfile(full_rel + ".md"):
                            kind = "breaks"
                        else:
                            kind = "already_broken"
                        out[s][kind] += 1
                        if len(out[s]["samples"]) < 8:
                            fix = moved.get(rel) or moved.get(rel + ".md")
                            out[s]["samples"].append({"doc": doc, "link": rel[:160], "kind": kind,
                                                      "fix": fix or ""})
            for m in _WIKI.finditer(text):
                stem = os.path.basename(m.group(1).strip())
                stem = stem[:-3] if stem.endswith(".md") else stem
                s = source_stems.get(stem)
                if not s:
                    continue
                kind = "still_resolves" if stem in after_stems else "breaks"
                out[s][kind] += 1
                if len(out[s]["samples"]) < 8 and kind == "breaks":
                    out[s]["samples"].append({"doc": doc, "link": f"[[{stem}]]", "kind": kind, "fix": ""})
    return out


def scan_indexes(vault_root: str, spark_dir: str, plan: dict, *, readlog_path: str = "",
                 search_db: str = "") -> dict:
    """按路径记着来源文件夹的索引各有几条。只读；search_db 用 immutable 打开，不碰 -wal/-shm。"""
    prefixes = [s + "/" for s in plan["sources"] + plan.get("gone", [])]

    def hit(p: object) -> bool:
        return isinstance(p, str) and any(p.startswith(x) or p.startswith("Spark/" + x) for x in prefixes)

    out: dict = {}
    for name in (".tags.json", ".related.json"):
        try:
            with open(os.path.join(spark_dir, name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            out[name] = None
            continue
        docs = data.get("docs") if isinstance(data, dict) else {}
        keys = sum(1 for k in docs if hit(k))
        vals = 0
        if name == ".related.json":
            vals = sum(1 for v in docs.values() for it in (v or []) if isinstance(it, dict) and hit(it.get("p")))
        out[name] = {"keys": keys, "values": vals}
    if readlog_path and os.path.isfile(readlog_path):
        n = 0
        with open(readlog_path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and (hit(r.get("path")) or hit(r.get("show"))):
                    n += 1
        out["reading-log.jsonl"] = n
    if search_db and os.path.isfile(search_db):
        import sqlite3
        try:
            conn = sqlite3.connect(f"file:{urllib.parse.quote(search_db)}?immutable=1", uri=True)
            try:
                out["search-index"] = sum(
                    conn.execute("SELECT count(*) FROM docs WHERE path LIKE ?", (f"Spark/{x}%",)).fetchone()[0]
                    for x in prefixes)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001  只是报告
            out["search-index"] = f"读不出来：{e}"
    return out


# ---------------------------------------------------------------- 服务（同 tools/migrate_state.check_activity）

def fetch_activity(url: str = SERVER_ACTIVITY) -> Optional[dict]:
    """问本机 Spark 服务的 /api/activity（只读 GET）。连不上（ConnectionRefused）返回 None；别的错误照抛。"""
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return None
        raise
    except ConnectionRefusedError:
        return None


def check_activity(fetch: Callable[[], Optional[dict]] = fetch_activity) -> str:
    """能动手返回一句说明；不能动手抛 MergeError。超时、HTTP 出错、回答不是 JSON 对象都算确认不了，不动手。"""
    try:
        data = fetch()
    except Exception as e:   # noqa: BLE001  确认不了就不动手
        raise MergeError(f"问不到 Spark 服务的 /api/activity（{type(e).__name__}: {e}），确认不了有没有任务在跑") from e
    if data is None:
        return "Spark 服务没开着"
    if not isinstance(data, dict):
        raise MergeError("/api/activity 回答的格式不对，确认不了有没有任务在跑")
    jobs = data.get("jobs")
    if type(jobs) is not int or jobs > 0:   # True/False 也是 int 的子类，不认
        raise MergeError(f"Spark 服务上有 {jobs} 个任务在跑，等它们跑完再并")
    if data.get("syncing") or data.get("phone_tasks"):
        raise MergeError("Spark 服务正在同步或在跑手机任务，等它完再并")
    home = data.get("spark_home")
    from core import paths
    if not home or os.path.realpath(home) != os.path.realpath(paths.spark_home()):
        raise MergeError(f"Spark 服务用的 SPARK_HOME 是 {home}，本工具是 {paths.spark_home()}，两边要一样"
                         "（锁和订阅列表都在那里）")
    return "Spark 服务开着，没有任务在跑"


# ---------------------------------------------------------------- 动手

def move_aside(path: str, folder: str) -> str:
    """跟 remote_tasks._to_trash 一样挪走、同名的另起「 2」，只是挪到给定的文件夹（试跑、测试用）。"""
    os.makedirs(folder, exist_ok=True)
    base = os.path.basename(path.rstrip(os.sep))
    dest, n = os.path.join(folder, base), 2
    while os.path.exists(dest):
        dest, n = os.path.join(folder, f"{base} {n}"), n + 1
    shutil.move(path, dest)
    return dest


def _fixed_header(text: str, old: str, new: str) -> Optional[str]:
    """把文件头里「节目: old」换成 new 以后的全文；没有这一行返回 None。"""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    lines = text[:end].split("\n")
    line_old = f"节目: {json.dumps(old, ensure_ascii=False)}"
    if line_old not in lines:
        return None
    lines = [f"节目: {json.dumps(new, ensure_ascii=False)}" if ln == line_old else ln for ln in lines]
    return "\n".join(lines) + text[end:]


def _set_subscription_folders(ids: list[str], folder: str, journal: list) -> list[str]:
    """在订阅列表自己的锁里把这些订阅的文件夹改成 folder；原来的记进 journal，撤回时在锁里改回去。"""
    from core import subscriptions_store as ss
    if not ids:
        return []
    with ss._store():
        items = ss._load_locked()
        old = {it.get("id"): it.get("folder") for it in items if it.get("id") in ids}
        missing = [i for i in ids if i not in old]
        if missing:
            raise MergeError(f"没有这条订阅：{'、'.join(missing)}")
        for it in items:
            if it.get("id") in ids:
                it["folder"] = folder
        ss._save_locked(items)

    def undo() -> None:
        with ss._store():
            items = ss._load_locked()
            for it in items:
                if it.get("id") in old:
                    it["folder"] = old[it["id"]]
            ss._save_locked(items)

    journal.append(("订阅改回原来的文件夹", undo))
    return list(old)


def apply_plan(vault_root: str, plan: dict, *, trash: Optional[Callable[[str], str]] = None,
               skip_related: bool = False, check_server: bool = True,
               fetch: Callable[[], Optional[dict]] = fetch_activity) -> dict:
    """按计划动手。拿锁之后再问一次服务、再算一遍计划（调用方传进来的计划只拿它的 --keep 和订阅选择）。
    中途出错：倒着撤回已经做的，抛 MergeError。收尾（标签、主页、相关推荐）出错不撤回，重跑补做。"""
    spark_dir = vault.spark_dir(vault_root)
    target = plan["target"]
    sources = plan["sources"] + plan.get("gone", [])
    cover = tuple(plan.get("cover") or ())
    keep = {e["id"]: e["keep"] for e in plan["entries"] if e["keep"] != target}
    if check_server:
        check_activity(fetch)
    if trash is None:
        from core import remote_tasks
        trash = remote_tasks._to_trash
    tdir = os.path.join(spark_dir, target)
    done: dict = {"moved": 0, "already": 0, "skipped_same": 0, "rows_added": 0, "notes_fixed": 0,
                  "subscriptions": [], "trashed": []}
    journal: list[tuple[str, Callable[[], None]]] = []
    with ExitStack() as locks:
        for name in [target, *sources]:
            locks.enter_context(core_manifest.manifest_lock(os.path.join(spark_dir, name)))
        if check_server:
            check_activity(fetch)
        fresh = build_plan(spark_dir, target, sources, keep=keep, cover=cover)
        if fresh["blockers"]:
            raise MergeError("；".join(fresh["blockers"]))
        try:
            _apply_locked(spark_dir, tdir, fresh, trash, journal, done)
        except BaseException as e:
            failed = []
            for what, undo in reversed(journal):
                try:
                    undo()
                except Exception as u:  # noqa: BLE001  撤回不了的记下来，接着撤别的
                    failed.append(f"{what}：{u}")
            if failed:
                raise MergeError(f"中途出错（{type(e).__name__}: {e}），撤回时有 {len(failed)} 步没撤成："
                                 + "；".join(failed)) from e
            raise MergeError(f"中途出错（{type(e).__name__}: {e}），已经全部撤回，笔记库跟动手前一样") from e

    try:
        done.update(_move_tags(vault_root, fresh))
        done.update(_move_remarks(vault_root, fresh))
        from apps.summit import pipeline
        pipeline.refresh_series_outputs(tdir)
        if not skip_related:
            from core import related_store
            done["related_rewritten"] = related_store.refresh(vault_root)
    except Exception as e:  # noqa: BLE001
        raise MergeError(f"文件和处理记录已经并好，收尾时出错（{type(e).__name__}: {e}）；重跑同一条命令会补做收尾") from e
    return done


def _apply_locked(spark_dir: str, tdir: str, plan: dict, trash: Callable[[str], str],
                  journal: list, done: dict) -> None:
    target = plan["target"]
    mans = {s: core_manifest.load(os.path.join(spark_dir, s)) for s in plan["sources"]}
    # a. 搬文件
    for m in plan["moves"]:
        src, dst = os.path.join(spark_dir, m["from"]), os.path.join(spark_dir, m["to"])
        if m["state"] == "same":
            done["skipped_same"] += 1
            continue
        if m["state"] == "already":
            done["already"] += 1
            continue
        made = []
        d = os.path.dirname(dst)
        while not os.path.isdir(d):
            made.append(d)
            d = os.path.dirname(d)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            raise MergeError(f"撞名：{m['to']}")
        os.rename(src, dst)

        def undo(src=src, dst=dst, made=made) -> None:
            os.rename(dst, src)
            for folder in made:   # 自己建的空文件夹拆掉
                try:
                    os.rmdir(folder)
                except OSError:
                    pass

        journal.append((f"挪回 {m['from']}", undo))
        if dst.endswith(".md"):
            atomic._note_search_index(dst)
        done["moved"] += 1
    # b. 笔记文件头
    for fx in plan["note_fixes"]:
        p = os.path.join(spark_dir, fx["path"])
        old = _read(p)
        new = _fixed_header(old, fx["from"], fx["to"])
        if new is None:
            continue
        atomic.write_text(p, new)
        journal.append((f"写回 {fx['path']}", lambda p=p, old=old: atomic.write_text(p, old)))
        done["notes_fixed"] += 1
    # c. 处理记录
    adds = []
    for e in plan["entries"]:
        if e["in_target"] or e["keep"] == target:
            continue
        row = copy.deepcopy(mans[e["keep"]]["entries"][e["keep_id"]])
        entry = row.setdefault("entry", {})
        for c in e["candidates"][1:]:
            other = mans.get(c["folder"], {}).get("entries", {}).get(c["id"]) or {}
            at = (other.get("entry") or {}).get("publish_at")
            if at and not entry.get("publish_at"):
                entry["publish_at"] = at
        adds.append((e["id"], row))
    adds.sort(key=lambda kv: str((kv[1].get("entry") or {}).get("publish_date") or ""))
    host = next((m.get("host_name") for m in mans.values() if m.get("host_name")), "")
    queued = [q for m in mans.values() for q in (m.get("queued_ids") or [])]

    def merge(m: dict) -> None:
        for eid, row in adds:
            if eid in m["entries"]:
                raise MergeError(f"目标里这期间多了 {eid}")
            row["rank"] = core_manifest.next_rank(m["entries"].values())
            m["entries"][eid] = row
        if host and not m.get("host_name"):
            m["host_name"] = host
        left = [q for q in dict.fromkeys(list(m.get("queued_ids") or []) + queued)
                if not (m["entries"].get(q) or {}).get("ok")]
        if left:
            m["queued_ids"] = left
        else:
            m.pop("queued_ids", None)

    if adds or queued or (host and not core_manifest.load(tdir).get("host_name")):
        mpath = core_manifest.path(tdir)
        with open(mpath, encoding="utf-8") as f:
            raw = f.read()
        core_manifest.update(tdir, merge)
        journal.append(("处理记录写回原文", lambda: atomic.write_text(mpath, raw)))
        done["rows_added"] = len(adds)
    # d. 订阅
    done["subscriptions"] = _set_subscription_folders(list(plan.get("cover") or []), tdir, journal)
    # e. 来源进废纸篓
    for s in plan["sources"]:
        full = os.path.join(spark_dir, s)
        dest = trash(full)
        journal.append((f"从废纸篓挪回 {s}", lambda dest=dest, full=full: shutil.move(dest, full)))
        done["trashed"].append(dest)


def _move_remarks(vault_root: str, plan: dict) -> dict:
    """旁路文件 Spark/.remarks.json 里的备注跟着并：来源里条目的记录换到目标里留下的那一行的 id 上（两边都有就合成一句，
    目标的在前）；来源文件夹本身的备注并到目标文件夹上。没有备注就不碰文件；重跑不重复。"""
    from core import remarks
    target = plan["target"]
    names = plan["sources"] + plan.get("gone", [])
    moves = [(c["id"], c["folder"], e["id"], target)
             for e in plan["entries"] for c in e["candidates"] if c["folder"] != target]
    skipped: list = []
    moved = remarks.move_item_records(moves, vault_root, skipped=skipped)
    out = {"remarks_moved": moved + remarks.move_source_records([(s, target) for s in names], vault_root)}
    if skipped:
        out["remarks_skipped"] = len(skipped)      # 目标行的 id 上已有别的文件夹的备注，这些没并
    return out


def _move_tags(vault_root: str, plan: dict) -> dict:
    """来源文件的标签并到留下那份的文件上（取并集，顺序：原有的在前）。计划里没记的（来源上次已经并掉了），
    目标里有同一个相对路径的文件就并过去；都找不到的删掉。"""
    from core import tags
    names = plan["sources"] + plan.get("gone", [])
    prefixes = tuple(s + "/" for s in names)
    counts = {"tags_merged": 0, "tags_dropped": 0}
    if not prefixes or not any(k.startswith(prefixes) for k in tags.load(vault_root)["docs"]):
        return counts
    spark_dir = vault.spark_dir(vault_root)
    tdir = os.path.join(spark_dir, plan["target"])

    def moved_itself(k: str) -> bool:
        """这个键就是搬过去的那个文件（相对路径不变）：先并它，留下那份自己的标签排在前面。"""
        to = plan["tag_map"].get(k) or ""
        return to.split("/", 1)[-1] == k.split("/", 1)[-1] and any(
            m["from"] == k for m in plan["moves"] if m["kind"] == "file")

    def change(data: dict) -> None:
        docs = data["docs"]
        for k in sorted(docs, key=lambda k: (not moved_itself(k), k)):
            if not k.startswith(prefixes):
                continue
            to = plan["tag_map"].get(k)
            if not to:
                rel = k.split("/", 1)[1] if "/" in k else ""
                for s in names:
                    if k.startswith(s + "/"):
                        rel = k[len(s) + 1:]
                if rel and inside(tdir, rel) and os.path.isfile(os.path.join(tdir, rel)):
                    to = f"{plan['target']}/{rel}"
            if to:
                docs[to] = list(dict.fromkeys(list(docs.get(to) or []) + list(docs[k])))
                counts["tags_merged"] += 1
            else:
                counts["tags_dropped"] += 1
            del docs[k]

    tags.update(vault_root, change)
    return counts


# ---------------------------------------------------------------- 打印

def format_plan(plan: dict, links: Optional[dict] = None, indexes: Optional[dict] = None) -> str:
    lines = [f"目标：{plan['target']}（现在 {plan['target_count']} 条，并完 {plan['after_count']} 条）", "",
             "| 来源 | 行 | 新的 | 重复 | 留这份 | 搬文件 | 撞名 | 会断的链接 | 本来就断的 | 只提文件夹 | 按文件名仍能开 |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for s in plan["sources"]:
        st = plan["per_source"][s]
        lk = (links or {}).get(s) or {}
        lines.append(f"| {s} | {st['rows']} | {st['new']} | {st['duplicate']} | {st['kept']} | {st['moves']} | "
                     f"{st['collisions']} | {lk.get('breaks', '-')} | {lk.get('already_broken', '-')} | "
                     f"{lk.get('folder_mention', '-')} | {lk.get('still_resolves', '-')} |")
    lines += ["", "每条内容留哪份："]
    for e in plan["entries"]:
        others = ", ".join(c["folder"] for c in e["candidates"][1:]) or "无"
        lines.append(f"- {e['id']} {e['title'][:60]}：留 {e['keep']}（{e['why']}）；扔 {others}")
    extra = [m for m in plan["moves"] if m["kind"] != "file"]
    lines += ["", f"搬文件：单集文件 {sum(1 for m in plan['moves'] if m['kind'] == 'file')} 个，"
                  f"日志和字幕缓存 {len(extra)} 个；笔记文件头改节目名 {len(plan['note_fixes'])} 篇；"
                  f"标签要并的键 {len(plan['tag_map'])} 个"]
    for m in plan["moves"]:
        if m["kind"] == "file":
            lines.append(f"  - [{m['state']}] {m['from']} → {m['to']}")
    lines += ["", "移进废纸篓：" + ("、".join(plan["trash"]) or "无")]
    if plan["subscriptions"]:
        lines.append("文件夹在来源里的订阅：" + "、".join(
            f"{h['name']}（{h['id']}，{'一起改' if h['id'] in plan['cover'] else '没指明'}）" for h in plan["subscriptions"]))
    if links:
        lines += ["", "链接样例："]
        for s, lk in links.items():
            for smp in lk["samples"]:
                lines.append(f"  - [{smp['kind']}] {smp['doc']} → {smp['link']}" + (f"（可改成 {smp['fix']}）" if smp["fix"] else ""))
    if indexes:
        lines += ["", "按路径记着来源的索引：" + json.dumps(indexes, ensure_ascii=False)]
    for w in plan["warnings"]:
        lines.append(f"注意：{w}")
    lines.append(f"不能动手的问题：{len(plan['blockers'])} 个")
    for b in plan["blockers"]:
        lines.append(f"不能动手：{b}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="把几个节目文件夹并进一个（默认只出计划）")
    ap.add_argument("--vault", default="", help="笔记库根目录（默认同 Spark 设置）")
    ap.add_argument("--target", required=True, help="目标文件夹，相对 Spark/")
    ap.add_argument("--source", action="append", default=[], help="来源文件夹，相对 Spark/，可以写多次")
    ap.add_argument("--keep", action="append", default=[], help="<条目 id>=<文件夹>：指定留哪份")
    ap.add_argument("--subscription", action="append", default=[],
                    help="文件夹在来源里的订阅 id：并的时候一起改到目标，可以写多次")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    ap.add_argument("--skip-related", action="store_true")
    ap.add_argument("--no-server-check", action="store_true", help="试跑临时副本用：不问 Spark 服务")
    ap.add_argument("--readlog", default="", help="阅读记录文件（只读，报告用）")
    ap.add_argument("--search-db", default="", help="全文索引文件（只读，报告用）")
    ap.add_argument("--trash-dir", default="", help="试跑用：来源文件夹挪到这里，不进 macOS 废纸篓")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not args.source:
        ap.error("至少给一个 --source")
    root = os.path.abspath(args.vault or vault.vault_root())
    spark_dir = vault.spark_dir(root)
    keep = dict(k.split("=", 1) for k in args.keep)
    try:
        plan = build_plan(spark_dir, args.target, args.source, keep, cover=tuple(args.subscription))
    except (MergeError, core_manifest.ManifestCorrupt) as e:
        print(f"出错：{e}", file=sys.stderr)
        return 2
    links = scan_links(root, spark_dir, plan)
    indexes = scan_indexes(root, spark_dir, plan, readlog_path=args.readlog, search_db=args.search_db)
    if args.json:
        print(json.dumps({"plan": plan, "links": links, "indexes": indexes}, ensure_ascii=False, indent=1))
    else:
        print(format_plan(plan, links, indexes))
    if not args.apply:
        return 1 if plan["blockers"] else 0
    if plan["blockers"]:
        print("有不能动手的问题，没有改任何东西", file=sys.stderr)
        return 1
    try:
        done = apply_plan(root, plan, skip_related=args.skip_related, check_server=not args.no_server_check,
                          trash=(lambda p: move_aside(p, args.trash_dir)) if args.trash_dir else None)
    except MergeError as e:
        print(f"没做完：{e}", file=sys.stderr)
        return 1
    print(json.dumps(done, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
