#!/usr/bin/env python3
"""把一个订阅里旧的「一篇存三份」（notes/、transcripts/、speech/）合成剪藏写法、一篇一个文件（core/triple_migrate.py）。
只在本机做，不联网，不调模型。默认只处理 Spark/信息/a16z。

    python3 tools/merge_a16z_triples.py --root <笔记库> --report <目录>                          # 只出报告（默认）
    python3 tools/merge_a16z_triples.py --root <笔记库> --report <目录> --apply --backup-dir <库外的目录>
    可选：--folder Spark/信息/<订阅>   换一个订阅（默认 Spark/信息/a16z）
          --locks-dir <目录>          处理记录锁的目录（不给跟服务端一样：Spark 设置目录下的 locks/）

做的事（每篇）：
1. 按文件名配对：notes/「YYYYMMDD 标题.md」↔ transcripts/、speech/「YYYYMMDD_标题.md」；跟处理记录里这一条
   （note_relative_path、relative_path、speech_relative_path）对一遍，对不上的记「要人看」。
2. 合成新文件（triple_migrate.merge），文件名就是 transcripts 那份的名字（YYYYMMDD_标题.md，
   同 filenames.sanitize_filename(标题, 80)，跟根目录现有的新写法文章同一个起名法），放在订阅文件夹根目录。
   正文开头结尾的站点杂项照 tools/clean_track_articles.plan 修剪（拿不准的不删）。
   有 speech 时 transcripts 的段落必须都在 speech 里，不然整篇不转（视频的整理稿和逐字记录不一致，等用户定）。
   标签：.tags.json 里这一期记着的（notes、speech、transcripts 的顺序找）写进文件头 tags，没有就不写。.tags.json 只读。
3. 写前逐篇核对（triple_migrate.verify），不过的不写，记「要人看」。
4. 根目录已经有同一原文链接（discuss.link_key 比）、另一条处理记录的新写法文章：不新建，记「已有新写法，跳过」，
   旧三份不动。根目录的同名文件是这一篇自己上次写的（处理记录这一行还是三份、或已指向它）、内容又跟算出来的不一样：
   记「要人看」，写明停在哪一步。
5. 同一个事务里把订阅总览页（<订阅>/<订阅>.md）和处理记录 overall_summary 里指向旧 notes/、transcripts/、speech/
   的链接换成新文件（有对照才换；对照：这次转成的，加上旧文件已经不在、同名新文件在、处理记录已指向它的）。

--apply 时：
- 先打印事前步骤：每台手机先同步、清空发件箱；停服务；关 Obsidian。
- 8760 端口和 SPARK_PORT 指的端口，有一个有人在听就不改（退出码 3）；每篇写之前再查一次，有人在听就停下。
- 数据线任务（SPARK_HOME/cable-tasks.json，读法同 tools/relayout_output.cable_queue）里有 waiting、running、
  路径在这个订阅下的：不改（退出码 5）。
- 必须给 --backup-dir，不能在笔记库里面，要跟笔记库在同一个磁盘上（挪文件只用 rename，不拷了再删）。
- 拿迁移锁（Spark/剪藏/.migrate-times.lock，跟 tools/migrate_feed_articles.py 共用，拿不到退出码 4）
  和这个订阅的处理记录锁（core/manifest.manifest_lock，服务端写文章时拿的同一把）。
- 每篇：再核对三份的 (大小, 修改时间, inode) 和内容 → 查三个备份位置都空 → 新文件原子写、不覆盖已有文件 →
  修改时间设成 notes 的 → 读回核对 → 处理记录里这一条改指向新文件（去掉整理稿、小结、英文整理稿几项，跟根目录
  新写法文章的行一样）→ 旧三份挪进 --backup-dir（保持相对笔记库的路径）并读回核对。不删任何文件；空了的
  notes/ 等文件夹留着。每篇的错（任何异常）单独接住，记进「没写成」，报告照写，写明新文件留在哪。
- 中途停下：再跑同一条命令（同一个 --backup-dir）。停在「新文件已写」「处理记录已改」之后的接着做完；停在挪了
  一两份之后的，从备份里认回已挪走的几份，新文件跟算出来的一字不差、处理记录已指向它，就把剩下的挪完。
- 再跑一遍什么都不改。

退出码：0 全部做完；1 有要人看、跳过、没写成、配不上的文件、换不了的链接；2 参数不对；3 服务开着；4 锁被占；
5 数据线还有这个订阅的任务没跑完。

不写 Spark/剪藏/.renames.json：那份改名记录只管剪藏、论文文件夹（core/clips.renamed、手机 Vault.clipRenames
都只认新旧路径都在剪藏式文件夹里的条目），tools/migrate_feed_articles.py 也没有给信息文章记改名的做法。
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import re
import sys
import unicodedata
import uuid
from datetime import datetime
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import clip_compose, clips, layout, paths, remarks, triple_migrate as tm  # noqa: E402
from core import manifest as core_manifest  # noqa: E402
from core import output_layout  # noqa: E402
from core import tags as core_tags  # noqa: E402
from core.discuss import link_key  # noqa: E402
from tools import clean_track_articles as ct  # noqa: E402
from tools import migrate_times as mt  # noqa: E402

DEFAULT_FOLDER = "Spark/信息/a16z"
DEFAULT_PORT = 8760
SERVER_PORT = mt.SERVER_PORT
BEFORE_NOTE = mt.BEFORE_NOTE    # 迁移前：每台手机先同步一次，把发件箱清空；停掉 Spark 服务；迁移时关掉 Obsidian
AFTER_NOTE = "迁移后：重启服务，每台手机再同步一次（旧的三份会从手机上消失，新文件会下到手机）"
CABLE_TASKS = "cable-tasks.json"
SAMPLES = 3
SAMPLE_LINES = 60

CONVERT, RESUME, SKIP, REVIEW = "合成", "接着做", "跳过", tm.REVIEW
EXISTING = "已有新写法，跳过"

_NOTE_NAME = re.compile(r"^(\d{8}) (.+)\.md$")
_PART_NAME = re.compile(r"^(\d{8})_(.+)\.md$")
_SUBS = r"(?:notes|transcripts|speech)"
# 尖括号写法（路径里可以有括号和空格）和普通写法分开认
_LINK_ANGLE_RE = re.compile(r"(\]\(<)(" + _SUBS + r"/[^>\n]+?\.md)(>\))")
_LINK_PLAIN_RE = re.compile(r"(\]\()(" + _SUBS + r"/[^)>\n]+?\.md)(\))")
# 换完以后还指向旧三个文件夹的链接（认不出写法的也算，如带 # 的、不是 .md 结尾的）
_LINK_LEFT_RE = re.compile(r"\]\((?:<(" + _SUBS + r"/[^>\n]*)|(" + _SUBS + r"/[^)\n]*))")
# 简报里的链接：<../../信息/a16z/notes/x.md>（前缀是从简报目录走到订阅文件夹的相对路径）
_BRIEF_LINK_RE = re.compile(r"(\]\(<)([^>\n]*?/)?(" + _SUBS + r"/[^>\n]+?\.md)(>\))")

# 测试用：再核对之前调一次（参数是这一篇的 item）。用来模拟「这时候文件被改了」。
_before_write = lambda item: None  # noqa: E731


def server_running(port: int = SERVER_PORT) -> bool:
    return mt.server_running(port)


def ports() -> list[int]:
    """要查的端口：8760，再加 SPARK_PORT 指的（不管它设成什么，8760 照查）。"""
    out = {DEFAULT_PORT}
    try:
        out.add(int(os.environ.get("SPARK_PORT") or DEFAULT_PORT))
    except ValueError:
        pass
    return sorted(out)


def busy_port() -> Optional[int]:
    for p in ports():
        if server_running(p):
            return p
    return None


def cable_blockers(folder_rel: str) -> list[str]:
    """数据线任务里 waiting、running、路径在这个订阅下的（直接读 SPARK_HOME/cable-tasks.json，不起 TaskBook）。
    读不出来也算挡着。"""
    p = os.path.join(paths.spark_home(), CABLE_TASKS)
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        return [f"{p} 读不出来，确认不了数据线任务队列"]
    prefix = folder_rel.rstrip("/") + "/"
    out = []
    for tid, t in sorted(data.items()):
        if not isinstance(t, dict) or t.get("state") not in ("waiting", "running"):
            continue
        task = t.get("task") if isinstance(t.get("task"), dict) else {}
        hits = [v for v in task.values() if isinstance(v, str) and (v.startswith(prefix) or v == prefix[:-1])]
        if hits:
            out.append(f"数据线任务 {tid}（{t.get('state')}：{hits[0]}）")
    return out


def _trim(text: str) -> dict:
    return ct.plan(text)


def _fix(orig: str, has_tr: bool) -> str:
    return ct._fix_block(orig, has_tr)


def _verify(res: tm.Result) -> list[str]:
    return tm.verify(res, fix=_fix, split=ct.split_groups, trim=_trim, drop=ct.drop_set)


# ---------------------------------------------------------------- 找三份

def _names(key: str) -> dict[str, str]:
    """这一篇三份应有的路径（相对订阅文件夹）。"""
    return {tm.NOTES: f"notes/{key[:8]} {key[9:]}.md", tm.TRANSCRIPTS: f"transcripts/{key}.md",
            tm.SPEECH: f"speech/{key}.md"}


def find_groups(folder: str) -> tuple[dict[str, dict[str, str]], list[tuple[str, str]]]:
    """{key: {sub: 路径}}（key 是「YYYYMMDD_标题」，配不齐的也在里面）和文件名认不出的 [(路径, 原因)]。"""
    names: dict[str, dict[str, str]] = {}
    bad = []
    for sub in tm.SUBDIRS:
        d = os.path.join(folder, sub)
        if not os.path.isdir(d) or os.path.islink(d):
            continue
        for fn in sorted(os.listdir(d)):
            if fn.startswith(".") or not fn.endswith(".md"):
                continue
            m = (_NOTE_NAME if sub == tm.NOTES else _PART_NAME).match(fn)
            if not m:
                bad.append((f"{sub}/{fn}", "文件名认不出（notes 要「YYYYMMDD 标题.md」，另两份要「YYYYMMDD_标题.md」）"))
                continue
            names.setdefault(f"{m.group(1)}_{m.group(2)}", {})[sub] = f"{sub}/{fn}"
    return names, bad


def find_triples(folder: str) -> tuple[list[dict], list[tuple[str, str]]]:
    """[{key, notes, transcripts, speech}] 和配不上的 [(路径, 原因)]（不看备份）。"""
    groups, orphans = find_groups(folder)
    triples = []
    for key, got in sorted(groups.items()):
        if tm.NOTES in got and tm.TRANSCRIPTS in got:
            triples.append({"key": key, **{s: got.get(s) for s in tm.SUBDIRS}})
        else:
            orphans += [(rel, "配不齐：notes 和 transcripts 两份都要有") for rel in got.values()]
    return triples, orphans


def _root_articles(folder: str) -> dict[str, str]:
    """订阅文件夹根目录的新写法文章：{原文链接的比较键: 文件名}。"""
    out = {}
    name = os.path.basename(folder)
    for fn in sorted(os.listdir(folder)):
        full = os.path.join(folder, fn)
        if not fn.endswith(".md") or fn.startswith(".") or fn == name + ".md" or not os.path.isfile(full):
            continue
        text = mt._read(full) or ""
        url = clips.frontmatter(text).get("url") or ""
        k = link_key(url) if isinstance(url, str) else ""
        if k:
            out.setdefault(k, fn)
    return out


def _tags_for(index: dict, spark_rel_folder: str, t: dict) -> Optional[list[str]]:
    for sub in tm.SUBDIRS:
        if t.get(sub):
            hit = index["docs"].get(f"{spark_rel_folder}/{t[sub]}")
            if hit:
                return list(hit)
    return None


def _stat_key(st: os.stat_result) -> tuple:
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _row_state(row: dict, t: dict, new_rel: str) -> str:
    """old：还是三份的行，几个路径跟这一篇对得上；new：已经指向新文件；别的返回空串。"""
    if row.get("relative_path") == new_rel and not row.get("note_relative_path") and not row.get("speech_relative_path"):
        return "new"
    if (row.get("note_relative_path") == t.get(tm.NOTES) and row.get("relative_path") == t.get(tm.TRANSCRIPTS)
            and (row.get("speech_relative_path") or None) == t.get(tm.SPEECH)
            and not row.get("speech_en_relative_path")):
        return "old"
    return ""


# ---------------------------------------------------------------- 计划

def _new_item(key: str, files: dict, present: set) -> dict:
    return {"key": key, "files": files, "present": sorted(present), "new": os.path.basename(files[tm.TRANSCRIPTS]),
            "kind": "三份" if files.get(tm.SPEECH) else "两份", "status": CONVERT, "reason": "", "row": None,
            "row_state": "", "stat": {}, "data": {}, "result": None, "partial": len(present) < len(files)}


def build(root: str, folder_rel: str = DEFAULT_FOLDER, backup: Optional[str] = None) -> dict:
    """列计划。backup：备份目录（给了的话，配不齐的那几份先到备份里找：上次挪了一两份就停下的，认回来接着做）。"""
    folder = os.path.join(root, *folder_rel.split("/"))
    source = os.path.basename(folder)
    plan: dict = {"root": root, "folder": folder_rel, "items": [], "orphans": [], "problems": [], "links": {}}
    if not os.path.isdir(folder):
        plan["problems"].append(f"订阅文件夹不在：{folder_rel}")
        return plan
    groups, plan["orphans"] = find_groups(folder)
    if not groups:
        return plan
    try:
        rows = core_manifest.load(folder)["entries"]
    except core_manifest.ManifestCorrupt as e:
        plan["problems"].append(f"处理记录读不出来：{e}")
        return plan
    by_note, by_rel = {}, {}
    for rid, row in rows.items():
        if isinstance(row, dict):
            if row.get("note_relative_path"):
                by_note[row["note_relative_path"]] = rid
            if row.get("relative_path"):
                by_rel[row["relative_path"]] = rid
    existing = _root_articles(folder)
    spark_rel_folder = layout.spark_rel(folder_rel) or folder_rel.split("/", 1)[-1]
    tag_index = core_tags.load(root)
    back_folder = os.path.join(backup, *folder_rel.split("/")) if backup else None
    claimed: dict[str, str] = {}    # 这次要写（或接着做）的新文件：{原文链接的比较键: 新文件名}
    for key, got in sorted(groups.items()):
        files, moved = dict(got), {}
        if not (tm.NOTES in got and tm.TRANSCRIPTS in got):
            # 配不齐：上次挪了一两份就停下的，到备份里找回另外几份
            if back_folder:
                for sub, rel in _names(key).items():
                    if sub not in got and os.path.isfile(os.path.join(back_folder, *rel.split("/"))):
                        files[sub], moved[sub] = rel, os.path.join(back_folder, *rel.split("/"))
            if not (tm.NOTES in files and tm.TRANSCRIPTS in files):
                plan["orphans"] += [(rel, "配不齐：notes 和 transcripts 两份都要有") for rel in got.values()]
                continue
        item = _new_item(key, files, set(got))
        plan["items"].append(item)
        try:
            _plan_item(item, folder, moved, rows, by_note, by_rel, existing, tag_index, spark_rel_folder, source)
        except tm.Review as e:
            item["status"], item["reason"] = REVIEW, str(e)
        except Exception as e:  # noqa: BLE001  一篇出错不连累别的
            item["status"], item["reason"] = REVIEW, f"算这一篇时出错：{type(e).__name__}: {e}"
        if item["status"] in (CONVERT, RESUME) and item["result"] is not None:
            k = link_key(item["result"].url)
            if k and k in claimed and claimed[k] != item["new"]:
                item["status"] = REVIEW
                item["reason"] = f"原文链接跟这次要转的 {claimed[k]} 一样，一个链接只转第一篇，这篇没转，等人看"
            elif k:
                claimed[k] = item["new"]
    plan["links"] = plan_links(folder, plan)
    return plan


def _plan_item(item, folder, moved, rows, by_note, by_rel, existing, tag_index, spark_rel_folder, source) -> None:
    texts = {}
    for sub, rel in item["files"].items():
        full = moved.get(sub) or os.path.join(folder, *rel.split("/"))
        if os.path.islink(full):
            raise tm.Review(f"{rel} 是符号链接")
        st = os.stat(full)
        with open(full, "rb") as f:
            data = f.read()
        if sub not in moved:
            item["stat"][sub] = _stat_key(st)
        item["data"][sub] = data
        try:
            texts[sub] = data.decode("utf-8")
        except UnicodeDecodeError:
            raise tm.Review(f"{rel} 不是 UTF-8")
    new_rel = item["new"]
    rid = by_note.get(item["files"][tm.NOTES]) or by_rel.get(new_rel)
    if rid is None:
        raise tm.Review("处理记录里没有这一条")
    state = _row_state(rows[rid], item["files"], new_rel)
    if not state:
        raise tm.Review("处理记录里这一条的路径跟磁盘上的文件对不上")
    item["row"], item["row_state"] = rid, state
    res = tm.merge(texts[tm.NOTES], texts[tm.TRANSCRIPTS], texts.get(tm.SPEECH), source=source,
                   tags=_tags_for(tag_index, spark_rel_folder, item["files"]), trim=_trim)
    bad = _verify(res)
    if bad:
        raise tm.Review("核对不过：" + "；".join(bad))
    # 旁路文件里这一期的备注（条目 id 不变，存法从旁路文件变成文件头和正文说明行）：写进新文件；旧记录写完再清
    sp = _spark_dir(folder)
    side = remarks.peek_item_note(rid, os.path.dirname(sp), spark_rel_folder) if sp else ""
    if side:
        res.text = remarks.with_file_note(res.text, side)
        item["remark_id"] = rid
        item["remark_folder"] = spark_rel_folder
    item["result"] = res
    target = os.path.join(folder, new_rel)
    step = {"old": "写完新文件之后、改处理记录之前", "new": "改完处理记录之后、挪旧文件之前"}[state]
    if item["partial"]:
        step = "挪了一部分旧文件之后"
    if os.path.lexists(target):
        if mt._read(target) == res.text:
            if item["partial"] and state != "new":
                raise tm.Review(f"上次停在{step}，可处理记录还没指向新文件")
            item["status"], item["reason"] = RESUME, f"上次停在{step}，新文件一字不差，接着做"
            return
        owner = by_rel.get(new_rel)
        if owner is None or owner == rid:
            raise tm.Review(f"根目录的 {new_rel} 是这一篇上次写的（停在{step}），内容跟算出来的不一样"
                            f"（可能后来被改过）；处理记录、旧文件都没动")
        if existing.get(link_key(res.url)) == new_rel:
            item["status"], item["reason"] = SKIP, f"{EXISTING}：{new_rel}"
            return
        raise tm.Review(f"根目录已经有同名文件 {new_rel}（另一条处理记录），原文链接不一样")
    if item["partial"]:
        raise tm.Review(f"上次停在{step}，可新文件 {new_rel} 不在")
    if link_key(res.url) in existing:
        item["status"], item["reason"] = SKIP, f"{EXISTING}：{existing[link_key(res.url)]}"
    elif state == "new":
        raise tm.Review("处理记录已经指向新文件，可新文件不在")


# ---------------------------------------------------------------- 总览页、overall_summary 里的链接

def overview_path(folder: str) -> str:
    return os.path.join(folder, os.path.basename(folder) + ".md")


def _old_links(text: str):
    """文字里指向旧三个文件夹的链接路径（尖括号写法、普通写法）。"""
    for rx in (_LINK_ANGLE_RE, _LINK_PLAIN_RE):
        for m in rx.finditer(text):
            yield m.group(2)


def _spark_dir(folder: str) -> Optional[str]:
    p = os.path.abspath(folder)
    while True:
        if os.path.basename(p) == "Spark":
            return p
        q = os.path.dirname(p)
        if q == p:
            return None
        p = q


def brief_files(folder: str) -> list[str]:
    """信息简报文件（绝对路径）：新布局 Spark/报告/简报、老位置 Spark/信息/简报、Spark/信息跟进/简报，
    再加 core/output_layout.brief_dir_in 认的那个。只看目录下直接的 .md，点开头的不算。"""
    spark = _spark_dir(folder)
    if spark is None:
        return []
    dirs = [output_layout.brief_dir_in(spark)]
    dirs += [os.path.join(spark, output_layout.REPORTS_DIR, output_layout.BRIEF_DIR)]
    dirs += [os.path.join(spark, d, layout.BRIEF_DIRNAME) for d in layout.TRACK_DIRNAMES]
    out, seen = [], set()
    for d in dirs:
        try:
            real = os.path.realpath(d)
            if real in seen or not os.path.isdir(d):
                continue
            seen.add(real)
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in names:
            full = os.path.join(d, fn)
            if fn.endswith(".md") and not fn.startswith(".") and os.path.isfile(full) and not os.path.islink(full):
                out.append(full)
    return out


def _same_dir(a: str, b: str) -> bool:
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _brief_target(m: re.Match, brief: str, folder: str) -> bool:
    """这条简报链接指的是不是这个订阅文件夹里的 notes/、transcripts/、speech/。"""
    prefix = m.group(2) or ""
    return _same_dir(os.path.normpath(os.path.join(os.path.dirname(brief), prefix)), folder)


def link_map(folder: str, done: list[dict]) -> dict[str, str]:
    """旧路径 → 新文件名。done：这次转成（或要转）的几篇；再加上以前转过的：旧文件已经不在、同名新文件在、
    处理记录已指向它（按文件名的对应关系认，_names）。"""
    out = {}
    for it in done:
        for rel in it["files"].values():
            out[rel] = it["new"]
    try:
        rows = core_manifest.load(folder)["entries"]
    except core_manifest.ManifestCorrupt:
        return out
    pointed = {r.get("relative_path") for r in rows.values() if isinstance(r, dict)
               and not r.get("note_relative_path") and not r.get("speech_relative_path")}
    rels = [rel for text in _link_texts(folder) for rel in _old_links(text)]
    for brief in brief_files(folder):
        text = mt._read(brief) or ""
        rels += [m.group(3) for m in _BRIEF_LINK_RE.finditer(text) if _brief_target(m, brief, folder)]
    for rel in rels:
        if rel in out or os.path.exists(os.path.join(folder, *rel.split("/"))):
            continue
        sub, fn = rel.split("/", 1)
        mm = (_NOTE_NAME if sub == tm.NOTES else _PART_NAME).match(fn)
        new = f"{mm.group(1)}_{mm.group(2)}.md" if mm else ""
        if new and new in pointed and os.path.isfile(os.path.join(folder, new)):
            out[rel] = new
    return out


def _overview_text(folder: str) -> Optional[str]:
    p = overview_path(folder)
    return mt._read(p) if os.path.isfile(p) else None


def _summary_text(folder: str) -> Optional[str]:
    try:
        s = core_manifest.load(folder).get("overall_summary")
    except core_manifest.ManifestCorrupt:
        return None
    return s if isinstance(s, str) else None


def _link_texts(folder: str) -> list[str]:
    return [t for t in (_overview_text(folder), _summary_text(folder)) if t]


def left_links(text: str) -> list[str]:
    """换完以后还指向 notes/、transcripts/、speech/ 的链接路径（排好序、去重）。"""
    out = set()
    for m in _LINK_LEFT_RE.finditer(text):
        out.add(m.group(1) or m.group(2))
    return sorted(out)


def rewrite_links(text: str, mapping: dict[str, str]) -> tuple[str, int, list[str]]:
    """(换过的字, 换了几处, 换完以后还指向旧文件夹的路径：没有对照的、认不出写法的)。"""
    n = [0]

    def sub(m):
        new = mapping.get(m.group(2))
        if new is None:
            return m.group(0)
        n[0] += 1
        return f"{m.group(1)}{new}{m.group(3)}"
    text = _LINK_ANGLE_RE.sub(sub, text)
    text = _LINK_PLAIN_RE.sub(sub, text)
    return text, n[0], left_links(text)


def rewrite_brief(text: str, brief: str, folder: str, mapping: dict[str, str]) -> tuple[str, int, list[str]]:
    """简报里的链接：前缀（../../信息/a16z/）原样留着，只换后面的 notes/x.md 为新文件名。
    指的不是这个订阅文件夹的不动。第三项：换完以后这个订阅里还指向旧三个文件夹的路径。"""
    n = [0]
    left: list[str] = []

    def sub(m):
        if not _brief_target(m, brief, folder):
            return m.group(0)
        new = mapping.get(m.group(3))
        if new is None:
            left.append(m.group(3))
            return m.group(0)
        n[0] += 1
        return f"{m.group(1)}{m.group(2) or ''}{new}{m.group(4)}"
    return _BRIEF_LINK_RE.sub(sub, text), n[0], sorted(set(left))


def plan_links(folder: str, plan: dict) -> dict:
    """要换的链接（只算，不写）：{overview, summary, briefs: 几处, unmapped: [换完以后还指向旧文件夹的路径]}。"""
    mapping = link_map(folder, [i for i in plan["items"] if i["status"] in (CONVERT, RESUME)])
    out = {"overview": 0, "summary": 0, "briefs": 0, "unmapped": []}
    miss: list[str] = []
    for key, text in (("overview", _overview_text(folder)), ("summary", _summary_text(folder))):
        if text:
            _t, out[key], m = rewrite_links(text, mapping)
            miss += m
    for brief in brief_files(folder):
        text = mt._read(brief)
        if text:
            _t, n, m = rewrite_brief(text, brief, folder, mapping)
            out["briefs"] += n
            miss += [f"{os.path.basename(brief)}：{r}" for r in m]
    out["unmapped"] = sorted(set(miss))
    return out


def _rewrite_file(path: str, fn) -> tuple[int, str, list[str]]:
    """读 path，fn(旧字) 给 (新字, 几处, 没换的)。有改动就在核对大小、修改时间、inode、内容没变之后写回（修改时间照旧）。
    返回 (写了几处, 错误, 没换的)。"""
    st = os.stat(path)
    old = mt._read(path)
    if old is None:
        return 0, "", []
    new, n, left = fn(old)
    if not n:
        return 0, "", left
    now = os.stat(path)
    if _stat_key(now) != _stat_key(st) or mt._read(path) != old:
        return 0, f"{os.path.basename(path)} 在换链接时被改了，没换", left
    mt._write_keep_times(path, new)
    return n, "", left


def apply_links(folder: str, done: list[dict], locks_dir: Optional[str]) -> dict:
    """在处理记录锁里换 overall_summary、总览页、信息简报里的链接。返回 {overview, summary, briefs, unmapped, error?}。"""
    mapping = link_map(folder, done)
    out = {"overview": 0, "summary": 0, "briefs": 0, "unmapped": []}
    miss: list[str] = []
    errors: list[str] = []

    def change(m: dict) -> None:
        s = m.get("overall_summary")
        if isinstance(s, str):
            new, out["summary"], left = rewrite_links(s, mapping)
            m["overall_summary"] = new
            miss.extend(left)
    kw = {"locks_dir": locks_dir} if locks_dir else {}
    core_manifest.update(folder, change, create=False, **kw)
    p = overview_path(folder)
    if os.path.isfile(p) and not os.path.islink(p):
        n, err, left = _rewrite_file(p, lambda t: rewrite_links(t, mapping))
        out["overview"] = n
        miss += left
        if err:
            errors.append("总览页在换链接时被改了，没换")
    for brief in brief_files(folder):
        n, err, left = _rewrite_file(brief, lambda t, b=brief: rewrite_brief(t, b, folder, mapping))
        out["briefs"] += n
        miss += [f"{os.path.basename(brief)}：{r}" for r in left]
        if err:
            errors.append(err)
    out["unmapped"] = sorted(set(miss))
    if errors:
        out["error"] = "；".join(errors)
    return out


# ---------------------------------------------------------------- 执行

def _fold(p: str) -> str:
    return unicodedata.normalize("NFC", p).casefold()


def _walks_into(path: str, vault: str) -> bool:
    """path 自己或它往上的哪一级（磁盘上存在的）跟笔记库是同一个目录（比 st_dev、st_ino，不看写法）。"""
    try:
        vst = os.stat(vault)
    except OSError:
        return False
    p = path
    while True:
        try:
            st = os.stat(p)
            if (st.st_dev, st.st_ino) == (vst.st_dev, vst.st_ino):
                return True
        except OSError:
            pass
        q = os.path.dirname(p)
        if q == p:
            return False
        p = q


def check_backup_dir(root: str, backup_dir: str) -> str:
    """备份目录：必须给，不能在笔记库里面，要跟笔记库在同一个磁盘上。返回绝对路径；不行抛 ValueError。"""
    if not backup_dir:
        raise ValueError("--apply 必须给 --backup-dir")
    b, v = os.path.realpath(os.path.expanduser(backup_dir)), os.path.realpath(root)
    # 笔记库在不分大小写的磁盘上：写法大小写、Unicode 形式不同也是同一个目录（同 core/manifest.lock_key）
    bf, vf = _fold(b), _fold(v).rstrip(os.sep)
    if bf == vf or bf.startswith(vf + os.sep) or _walks_into(b, v):
        raise ValueError(f"备份目录不能在笔记库里面：{backup_dir}")
    os.makedirs(b, exist_ok=True)
    if os.stat(b).st_dev != os.stat(v).st_dev:
        raise ValueError(f"备份目录跟笔记库不在同一个磁盘上（挪文件只用 rename）：{backup_dir}")
    return b


def _write_new(path: str, text: str) -> None:
    """原子写，不覆盖已有的文件：先写临时文件，再 link 到目标（目标已有就失败），最后去掉临时文件名。"""
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _new_row(row: dict, new_rel: str) -> None:
    row["relative_path"] = new_rel
    row["speech_relative_path"] = None
    for k in ("note_relative_path", "speech_en_relative_path", "speech_lang_mode"):
        row.pop(k, None)


def _set_times(target: str, folder: str, backup: str, folder_rel: str, item: dict) -> None:
    """新文件的修改时间设成 notes 的（notes 已经挪进备份的话，用备份里那份的；挪文件不改修改时间）。"""
    rel = item["files"][tm.NOTES]
    for src in (os.path.join(folder, *rel.split("/")), os.path.join(backup, *folder_rel.split("/"), *rel.split("/"))):
        try:
            nst = os.stat(src)
        except OSError:
            continue
        os.utime(target, ns=(nst.st_atime_ns, nst.st_mtime_ns))
        return


def apply_item(root: str, folder_rel: str, item: dict, backup: str, locks_dir: Optional[str]) -> Optional[str]:
    """写一篇。成功返回 None，没写成返回原因（这一篇停在哪一步写清楚）。"""
    folder = os.path.join(root, *folder_rel.split("/"))
    res: tm.Result = item["result"]
    target = os.path.join(folder, item["new"])
    present = item["present"]
    _before_write(item)
    for sub in present:
        rel = item["files"][sub]
        full = os.path.join(folder, *rel.split("/"))
        try:
            st = os.stat(full)
            with open(full, "rb") as f:
                now = f.read()
        except OSError as e:
            return f"写前核对失败：{rel}：{e}"
        if _stat_key(st) != item["stat"][sub] or now != item["data"][sub]:
            return f"写前核对，{rel} 跟算的时候不一样（可能正在编辑或刚同步），没写"
    dests = {sub: os.path.join(backup, *folder_rel.split("/"), *item["files"][sub].split("/")) for sub in present}
    taken = [d for d in dests.values() if os.path.lexists(d)]
    if taken:
        return f"备份位置已经有文件：{taken[0]}，这篇没动"
    if os.path.lexists(target):
        if mt._read(target) != res.text:
            return f"{item['new']} 已经有了，内容跟算出来的不一样，没写"
        _set_times(target, folder, backup, folder_rel, item)    # 接着做：修改时间也照 notes 的设
    else:
        _write_new(target, res.text)
        _set_times(target, folder, backup, folder_rel, item)
    if mt._read(target) != res.text:
        return "新文件读回来跟算出来的不一样（旧三份没动，处理记录没改）"

    def change(m: dict) -> str:
        row = m["entries"].get(item["row"])
        if not isinstance(row, dict):
            return "处理记录里这一条不见了"
        state = _row_state(row, item["files"], item["new"])
        if state == "old":
            _new_row(row, item["new"])
        elif state != "new":
            return "处理记录里这一条的路径变了"
        return ""
    kw = {"locks_dir": locks_dir} if locks_dir else {}
    why = core_manifest.update(folder, change, create=False, **kw)
    if why:
        return f"新文件已写，{why}，处理记录没改、旧三份没动"
    for sub in present:
        rel = item["files"][sub]
        full = os.path.join(folder, *rel.split("/"))
        dest = dests[sub]
        if os.path.lexists(dest):
            return f"备份位置已经有文件：{dest}（{rel} 没挪；处理记录已改）"
        if _stat_key(os.stat(full)) != item["stat"][sub]:
            return f"挪之前 {rel} 又被改了，没挪（处理记录已改）"
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.rename(full, dest)
        with open(dest, "rb") as f:
            if f.read() != item["data"][sub]:
                return f"{rel} 挪到备份后读回来不一样：{dest}"
    if item.get("remark_id"):   # 备注已经在新文件里：旁路文件里的记录最后清（中途停下重跑时，新文件跟算出来的一样）
        sp = _spark_dir(folder)
        if sp:
            remarks.take_item_note(item["remark_id"], os.path.dirname(sp), item.get("remark_folder") or "")
    return None


def _where_new(folder: str, item: dict) -> str:
    p = os.path.join(folder, item["new"])
    return f"（新文件留在 {p}）" if os.path.lexists(p) else "（没写新文件）"


def touch_lock(path: Optional[str]) -> None:
    """迁移锁超过 10 分钟没动就算没人用（mt.LOCK_STALE_SECONDS）：每写完一篇碰一下，长任务不会被当成过期。"""
    if path:
        try:
            os.utime(path, None)
        except OSError:
            pass


def release_lock(path: Optional[str]) -> bool:
    """放迁移锁：先读锁里的 pid，是自己的才删（锁过期被别人接手了，不能删别人的）。返回删没删。"""
    if not path:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            owner = f.read().split(None, 1)
    except OSError:
        return False
    if not owner or owner[0] != str(os.getpid()):
        return False
    try:
        os.remove(path)
    except OSError:
        return False
    return True


def run(root: str, folder_rel: str = DEFAULT_FOLDER, *, apply: bool = False, backup_dir: Optional[str] = None,
        locks_dir: Optional[str] = None, lock_path: Optional[str] = None) -> dict:
    root = os.path.abspath(os.path.expanduser(root))
    backup = check_backup_dir(root, backup_dir or "") if apply else (
        os.path.realpath(os.path.expanduser(backup_dir)) if backup_dir else None)
    folder = os.path.join(root, *folder_rel.split("/"))
    kw = {"locks_dir": locks_dir} if locks_dir else {}
    lock = core_manifest.manifest_lock(folder, **kw) if apply else contextlib.nullcontext()
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    with lock:
        plan = build(root, folder_rel, backup)
        plan.update(apply=apply, backup_dir=backup, started=started, written=0)
        if apply:
            stopped = ""
            for item in plan["items"]:
                if item["status"] not in (CONVERT, RESUME):
                    continue
                if not stopped:
                    p = busy_port()
                    if p is not None:
                        stopped = f"{p} 端口有人在听（Spark 服务开着），停下没写"
                if stopped:
                    item["write_failed"] = stopped
                    continue
                try:
                    why = apply_item(root, folder_rel, item, backup, locks_dir)
                except Exception as e:  # noqa: BLE001  一篇出错不连累别的，报告照写
                    why = f"出错：{type(e).__name__}: {e}"
                if why:
                    item["write_failed"] = why + _where_new(folder, item)
                else:
                    item["written"] = True
                    plan["written"] += 1
                touch_lock(lock_path)
            touch_lock(lock_path)
            try:
                plan["links"] = apply_links(folder, [i for i in plan["items"] if i.get("written")], locks_dir)
            except Exception as e:  # noqa: BLE001
                plan["links"] = {"overview": 0, "summary": 0, "briefs": 0, "unmapped": [], "error": f"{type(e).__name__}: {e}"}
            if plan["links"].get("error"):
                plan["problems"].append("换链接：" + plan["links"]["error"])
    plan["finished"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return plan


# ---------------------------------------------------------------- 报告

def _diff(old: str, new: str, n: int) -> list[str]:
    d = list(difflib.unified_diff(old.split("\n"), new.split("\n"), "旧", "新", lineterm="", n=1))
    return d[:n] + ([f"…（还有 {len(d) - n} 行）"] if len(d) > n else [])


def summary_counts(plan: dict) -> dict:
    items = plan["items"]
    todo = [i for i in items if i["status"] in (CONVERT, RESUME)]
    links = plan.get("links") or {}
    return {
        "notes": len(items),
        "to_merge": len(todo),
        "three": sum(1 for i in todo if i["kind"] == "三份"),
        "two": sum(1 for i in todo if i["kind"] == "两份"),
        "resume": sum(1 for i in items if i["status"] == RESUME),
        "skipped": sum(1 for i in items if i["status"] == SKIP),
        "review": sum(1 for i in items if i["status"] == REVIEW),
        "orphans": len(plan["orphans"]),
        "written": plan.get("written", 0),
        "write_failed": sum(1 for i in items if i.get("write_failed")),
        "notes_moved": sum(i["result"].moved_notes for i in todo if i["result"]),
        "trimmed": sum(1 for i in todo if i["result"] and i["result"].trim.get("status") == "change"),
        "links_overview": links.get("overview", 0),
        "links_summary": links.get("summary", 0),
        "links_briefs": links.get("briefs", 0),
        "links_unmapped": len(links.get("unmapped") or []),
    }


def report_json(plan: dict) -> dict:
    out = {k: plan.get(k) for k in ("root", "folder", "apply", "backup_dir", "started", "finished", "problems", "links")}
    out["counts"] = summary_counts(plan)
    out["orphans"] = [{"file": f, "reason": r} for f, r in plan["orphans"]]
    out["items"] = []
    for i in plan["items"]:
        r: Optional[tm.Result] = i["result"]
        out["items"].append({
            "key": i["key"], "files": i["files"], "new": i["new"], "kind": i["kind"], "status": i["status"],
            "reason": i["reason"], "row": i["row"], "written": bool(i.get("written")),
            "write_failed": i.get("write_failed"),
            "body_from": r.body_from if r else None, "notes_moved": r.moved_notes if r else None,
            "carried": r.carried if r else None, "trim": r.trim if r else None, "hints": r.notes if r else None,
        })
    return out


def report_markdown(plan: dict) -> str:
    c = summary_counts(plan)
    applied = plan.get("apply")
    L = [f"# {plan['folder']}：旧的三份合成剪藏写法（{'已写入' if applied else '只出报告，没写文件'}）", "",
         f"- 笔记库：{plan['root']}", f"- 开始：{plan.get('started')}", f"- 结束：{plan.get('finished')}"]
    if applied:
        L.append(f"- 备份：{plan.get('backup_dir')}")
    L += ["", "## 总数", "", "| 项 | 篇数 |", "|---|---|",
          f"| 找到的（notes 和 transcripts 配得上） | {c['notes']} |",
          f"| 要合成 | {c['to_merge']} |", f"| 其中三份齐 | {c['three']} |", f"| 其中只有两份 | {c['two']} |",
          f"| 其中接着上次做 | {c['resume']} |",
          f"| 跳过（已有新写法） | {c['skipped']} |", f"| 要人看（没转） | {c['review']} |",
          f"| 配不上的文件 | {c['orphans']} |", f"| 正文修剪了杂项 | {c['trimmed']} |",
          f"| 搬的笔记（处） | {c['notes_moved']} |",
          f"| 总览页换的链接（处） | {c['links_overview']} |",
          f"| 处理记录总览换的链接（处） | {c['links_summary']} |",
          f"| 信息简报换的链接（处） | {c['links_briefs']} |",
          f"| 换不了的链接 | {c['links_unmapped']} |"]
    if applied:
        L += [f"| 已写 | {c['written']} |", f"| 没写成 | {c['write_failed']} |"]
    for p in plan["problems"]:
        L += ["", f"- 问题：{p}"]
    review = [i for i in plan["items"] if i["status"] == REVIEW]
    if review:
        L += ["", "## 要人看（整篇没转，旧文件没动）", ""]
        L += [f"- `{i['files'].get('notes')}`：{i['reason']}" for i in review]
    skipped = [i for i in plan["items"] if i["status"] == SKIP]
    if skipped:
        L += ["", "## 跳过（旧三份没动）", ""]
        L += [f"- `{i['files'].get('notes')}`：{i['reason']}" for i in skipped]
    if plan["orphans"]:
        L += ["", "## 配不上的文件（没动）", ""]
        L += [f"- `{f}`：{r}" for f, r in plan["orphans"]]
    failed = [i for i in plan["items"] if i.get("write_failed")]
    if failed:
        L += ["", "## 没写成", ""]
        L += [f"- `{i['new']}`：{i['write_failed']}" for i in failed]
    unmapped = (plan.get("links") or {}).get("unmapped") or []
    if unmapped:
        L += ["", "## 换不了的链接（换完以后还指向 notes/、transcripts/、speech/）", ""] + [f"- `{r}`" for r in unmapped]
    todo = [i for i in plan["items"] if i["status"] in (CONVERT, RESUME)]
    if todo:
        L += ["", "## 每篇", "", "| 新文件 | 几份 | 正文取自 | 笔记（处） | 以前的划线 | 杂项修剪 | 状态 |",
              "|---|---|---|---|---|---|---|"]
        for i in todo:
            r: tm.Result = i["result"]
            trim = r.trim.get("status")
            trim_s = f"去掉 {len(r.trim.get('dropped') or [])} 块" if trim == "change" else \
                "没有要去的" if trim == "same" else f"没修剪（{trim}）"
            state = ("已写" if i.get("written") else "没写成" if i.get("write_failed") else i["status"]) \
                if applied else i["status"]
            L.append(f"| {i['new']} | {i['kind']} | {r.body_from} | {r.moved_notes} | {r.carried} | {trim_s} | {state} |")
        hints = [(i, h) for i in todo for h in i["result"].notes]
        if hints:
            L += ["", "### 提示", ""] + [f"- `{i['new']}`：{h}" for i, h in hints]
        dropped = [(i, d) for i in todo for d in i["result"].trim.get("dropped") or []]
        if dropped:
            L += ["", "### 修剪掉的杂项块（每块写前 80 字）", ""]
            L += [f"- `{i['new']}`：`{d.replace(chr(10), ' ').replace('`', '')}`" for i, d in dropped]
        L += ["", "## 前后对比（3 篇）", ""]
        picks = [i for i in todo if i["kind"] == "三份"][:2] + [i for i in todo if i["kind"] == "两份"][:1]
        for i in (picks or todo)[:SAMPLES]:
            r = i["result"]
            L += [f"### {i['new']}（{i['kind']}，正文取自 {r.body_from}）", "", "notes → 新文件：", "", "```diff"]
            L += _diff(r.sources[tm.NOTES], r.text, SAMPLE_LINES)
            L += ["```", "", f"{r.body_from} 的正文 → 新文件的正文：", "", "```diff"]
            L += _diff(r.body_source, clip_compose.body_of(r.text), SAMPLE_LINES)
            L += ["```", ""]
    L += ["", "## 没做的事", "",
          "- 没写 Spark/剪藏/.renames.json：它只管剪藏、论文文件夹的改名，信息文章没有对应做法。",
          "- 没改 .tags.json、.related.json 里的旧路径。",
          "- 空了的 notes/、transcripts/、speech/ 文件夹留着。"]
    return "\n".join(L) + "\n"


def write_reports(plan: dict, out_dir: str) -> tuple[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    # 带微秒：同一秒跑两次也按名字排得出先后
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    base = os.path.join(out_dir, f"三份合并报告-{stamp}{'-apply' if plan.get('apply') else ''}")
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write(report_markdown(plan))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(report_json(plan), f, ensure_ascii=False, indent=1)
    return base + ".md", base + ".json"


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="旧的「一篇存三份」信息文章合成剪藏写法（默认只出报告）")
    ap.add_argument("--root", required=True, help="笔记库根目录（下面有 Spark/）")
    ap.add_argument("--folder", default=DEFAULT_FOLDER, help=f"订阅文件夹，相对笔记库（默认 {DEFAULT_FOLDER}）")
    ap.add_argument("--report", required=True, help="报告（Markdown 和 JSON）放在哪个目录")
    ap.add_argument("--apply", action="store_true", help="真的写；不带只出报告")
    ap.add_argument("--backup-dir", default=None, help="旧三份挪到哪（带 --apply 时必须给，不能在笔记库里面）")
    ap.add_argument("--locks-dir", default=None, help="处理记录锁的目录；不给跟服务端一样")
    a = ap.parse_args(argv)
    print(BEFORE_NOTE)
    print(AFTER_NOTE)
    root = os.path.abspath(os.path.expanduser(a.root))
    if not os.path.isdir(os.path.join(root, "Spark")):
        print(f"{root} 下面没有 Spark/，不是笔记库", file=sys.stderr)
        return 2
    lock = None
    if a.apply:
        try:
            check_backup_dir(root, a.backup_dir or "")
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        p = busy_port()
        if p is not None:
            print(f"{p} 端口有人在听（Spark 服务开着），没改。先停掉服务。", file=sys.stderr)
            return 3
        blockers = cable_blockers(a.folder)
        if blockers:
            print("数据线还有这个订阅的任务没跑完，没改：" + "；".join(blockers), file=sys.stderr)
            return 5
        lock = mt._take_lock(root)
        if lock is None:
            print("另一个迁移正在改这个笔记库（Spark/剪藏/.migrate-times.lock），没改。", file=sys.stderr)
            return 4
    try:
        if a.apply:
            n = mt.clean_tmp(root)
            if n:
                print(f"清掉了上次中断留下的临时文件 {n} 个（.md.<随机串>.tmp）")
        plan = run(root, a.folder, apply=a.apply, backup_dir=a.backup_dir, locks_dir=a.locks_dir, lock_path=lock)
    finally:
        release_lock(lock)
    md, js = write_reports(plan, os.path.abspath(os.path.expanduser(a.report)))
    c = summary_counts(plan)
    print(f"要合成 {c['to_merge']} 篇（三份 {c['three']}，两份 {c['two']}），跳过 {c['skipped']}，要人看 {c['review']}，"
          f"已写 {c['written']}，没写成 {c['write_failed']}。报告：{md}  {js}")
    if a.apply and c["written"]:
        print("跑完要在电脑上手动触发一次同步。")
    bad = c["review"] or c["skipped"] or c["write_failed"] or c["orphans"] or c["links_unmapped"] or plan["problems"]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
