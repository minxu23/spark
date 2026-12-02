"""旧输出的处理记录修复；不保存，由调用方控制事务。"""
from __future__ import annotations
import os
import re
import sys
from typing import Optional
from core import manifest as core_manifest

_MD_VIDEO_LINK_RE = re.compile(r"^-\s*(?:视频)?链接：(\S+)", re.MULTILINE)
_MD_TITLE_RE = re.compile(r"^#\s*(.+)")
_MD_FNAME_RANK_RE = re.compile(r"^(\d+)_")
_MD_DURATION_RE = re.compile(r"^-\s*时长：约\s*(\S+)", re.MULTILINE)
_MD_SUMMARY_SECTION_RE = re.compile(r"^## (?:议题|单集)小结\s*\n+(.*?)(?=\n## |\Z)", re.MULTILINE | re.DOTALL)
_MD_SUMMARY_TLDR_RE = re.compile(r"^\*\*(.+?)\*\*\s*$", re.MULTILINE)


def _parse_duration_display(text: str) -> int:
    parts = text.strip().split(":")
    try:
        parts = [int(p) for p in parts]
    except ValueError:
        return 0
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def _parse_summary_section(content: str) -> Optional[dict]:
    m = _MD_SUMMARY_SECTION_RE.search(content)
    if not m:
        return None
    section = m.group(1).strip()
    if not section:
        return None
    tldr_m = _MD_SUMMARY_TLDR_RE.match(section)
    if tldr_m:
        tldr = tldr_m.group(1).strip()
        body = section[tldr_m.end():].strip()
    else:
        tldr, body = "", section
    return {"tldr": tldr, "body": body}


_SOURCE_TYPE_HINTS = (("RSS/Atom 订阅源", "rss"), ("微信公众号文章", "wechat"), ("网页文章正文", "article"),
                      ("节目官方发布", "substack"))


def _source_type_from_header(content: str) -> str:
    """从文字记录开头的「文字记录来源」一行反推来源类型（见 render_transcript_md）。"""
    head = content[:2000]
    for hint, kind in _SOURCE_TYPE_HINTS:
        if hint in head:
            return kind
    return ""


def _bootstrap_manifest_from_disk(out_dir: str, manifest: dict) -> bool:
    """兼容"在引入 .manifest.json 之前就已经生成好"的旧输出：
    扫描 transcripts/ 和 speech/ 目录下、还没登记在 manifest 里的 .md 文件，
    从文件内容里的"视频链接"行解析出视频 id、从文件名前缀解析出编号，把它们
    补登记进 manifest。不这样做的话，续跑/按新顺序重新生成时会把这些其实已经
    生成好的旧文件当成"没处理过"，白白重新下载字幕、重新调用一遍 LLM。
    返回是否有改动（有改动调用方需要负责保存 manifest）。
    """
    from .pipeline import _extract_entry_id
    manifest_entries = manifest["entries"]
    known_paths = {
        e.get(key) for e in manifest_entries.values() for key in ("relative_path", "speech_relative_path", "speech_en_relative_path")
        if e.get(key)
    }
    changed = False
    for sub in ("transcripts", "speech"):
        d = os.path.join(out_dir, sub)
        if not os.path.isdir(d):
            continue
        for fname in sorted(os.listdir(d)):
            if not fname.endswith(".md"):
                continue
            rel = os.path.join(sub, fname)
            if rel in known_paths:
                continue
            try:
                with open(os.path.join(d, fname), encoding="utf-8") as f:
                    content = f.read()
            except OSError:
                continue
            m = _MD_VIDEO_LINK_RE.search(content)
            if not m:
                continue
            vid = _extract_entry_id(m.group(1))
            if not vid:
                continue
            # 先按链接找已登记的条目：RSS 条目的 id 来自 guid、从链接算不回来，按 id 找不到就会
            # 另造一条 id 永远对不上的幽灵记录，下次更新把文章当新条目重做一遍
            link = m.group(1).strip()
            for known_id, known_row in manifest_entries.items():
                if str((known_row.get("entry") or {}).get("url") or "").strip() == link:
                    vid = known_id
                    break
            rank_m = _MD_FNAME_RANK_RE.match(fname)
            rank = int(rank_m.group(1)) if rank_m else None
            first_line = content.splitlines()[0] if content else ""
            title_m = _MD_TITLE_RE.match(first_line)
            title = title_m.group(1).strip() if title_m else os.path.splitext(fname)[0]
            dur_m = _MD_DURATION_RE.search(content)
            duration = _parse_duration_display(dur_m.group(1)) if dur_m else 0
            summary = _parse_summary_section(content)

            row = manifest_entries.get(vid)
            if row is None:
                entry = {"id": vid, "title": title, "url": m.group(1), "duration": duration, "is_raw_session": False}
                source_type = _source_type_from_header(content)
                if source_type:
                    entry["source_type"] = source_type   # 文章类来源不走字幕 / 不生成整理稿，得记下来
                row = core_manifest.new_row(
                    rank=rank,
                    entry=entry,
                    ok=True, error=None, relative_path=None, speech_relative_path=None,
                    summary=summary,
                )
                manifest_entries[vid] = row
            if row.get("rank") is None:
                row["rank"] = rank
            if not row["entry"].get("duration"):
                row["entry"]["duration"] = duration
            if not row.get("summary") and summary:
                row["summary"] = summary
            if sub == "transcripts" and not row.get("relative_path"):
                row["relative_path"] = rel
                row["ok"] = True
            elif sub == "speech":
                key = "speech_en_relative_path" if fname.endswith("_EN.md") else "speech_relative_path"
                if not row.get(key):
                    row[key] = rel
                if not row.get("speech_lang_mode") and row.get("speech_en_relative_path") and row.get("speech_relative_path"):
                    row["speech_lang_mode"] = "separate"
            known_paths.add(rel)
            changed = True
    return changed


_MAX_MISPOINTED_ROWS = 3   # 一个文件夹一次最多修这么多行指错；超过就当规则有问题，一行都不改


def _row_link_keys(vid: str, row: dict) -> set[str]:
    """能认出这一行的链接写法：条目编号、完整链接。"""
    entry = row.get("entry") or {}
    keys = {vid, str(entry.get("id") or ""), str(entry.get("url") or "").strip()}
    keys.discard("")
    return keys


def _file_owner(path: str, vid: str, row: dict, manifest_entries: dict) -> str:
    """看文件头的「视频链接」：返回 "mine"（是这一行的，或没有链接、读不了，照旧当作是这一行的）、
    "other"（正好对上同一份记录里的另一行，证据确凿）、"unknown"（对不上任何一行，认不出）。"""
    from .pipeline import _extract_entry_id
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(2000)
    except OSError:
        return "mine"
    m = _MD_VIDEO_LINK_RE.search(head)
    if not m:
        return "mine"
    link = m.group(1).strip()
    keys = {_extract_entry_id(link), link}
    if keys & _row_link_keys(vid, row):
        return "mine"
    for other_id, other_row in manifest_entries.items():
        if other_id != vid and isinstance(other_row, dict) and keys & _row_link_keys(other_id, other_row):
            return "other"
    return "unknown"


def _repair_manifest_paths(out_dir: str, manifest: dict) -> tuple[bool, int]:
    """校验 manifest 里已登记议题的产物文件是否真的还在原地（比如手动改过文件名、
    或者改名/重排时中途出过问题）：
    - 文件在原路径，但文件头的视频链接正好是同一份记录里另一行的（重编号中途被杀后互相指错）：同下面两种处理；
      一次超过 3 行这样，当规则问题，这个文件夹不改；对不上任何一行的，保持原样；
    - 文件不在原路径了，但能在别处按"视频链接"匹配到同一个视频的文件——修正路径指向真实文件；
    - 哪儿都找不到——判定内容已经丢失，把这条记录重置为"未处理"（清空 ok/小结/路径），
      下次跑的时候会被正常重新完整生成，而不是一直误报"已完成"却实际打不开文件。
    返回 (是否有改动, 被重置为待处理的议题数)。
    """
    from .pipeline import _extract_entry_id
    manifest_entries = manifest["entries"]
    url_to_path: dict[tuple[str, str], str] = {}
    for sub in ("transcripts", "speech"):
        d = os.path.join(out_dir, sub)
        if not os.path.isdir(d):
            continue
        for fname in sorted(os.listdir(d)):
            if not fname.endswith(".md"):
                continue
            rel = os.path.join(sub, fname)
            try:
                with open(os.path.join(d, fname), encoding="utf-8") as f:
                    head = f.read(2000)
            except OSError:
                continue
            m = _MD_VIDEO_LINK_RE.search(head)
            if not m:
                continue
            vid = _extract_entry_id(m.group(1))
            url_to_path.setdefault((vid, sub, fname.endswith("_EN.md")), rel)
            # 也按链接原文登记：RSS 条目的 id 来自 guid 而不是链接，从链接算不回 id，
            # 但 manifest 里记着它的链接，按链接就能对上
            url_to_path.setdefault((m.group(1).strip(), sub, fname.endswith("_EN.md")), rel)

    # 文件在，但文件头的链接正好是另一行的：指错。对不上任何一行的认不出，保持原样、记一行。
    mispointed: set[tuple[str, str]] = set()
    for vid, row in manifest_entries.items():
        for key in ("relative_path", "speech_relative_path", "speech_en_relative_path"):
            rel = row.get(key)
            if not rel or not os.path.exists(os.path.join(out_dir, rel)):
                continue
            owner = _file_owner(os.path.join(out_dir, rel), vid, row, manifest_entries)
            if owner == "other":
                mispointed.add((vid, key))
            elif owner == "unknown":
                print(f"[repair] 认不出文件头链接，保持原样：{os.path.basename(out_dir)}/{rel}", file=sys.stderr)
    mispointed_rows = {vid for vid, _ in mispointed}
    if len(mispointed_rows) > _MAX_MISPOINTED_ROWS:
        print(f"[repair] 警告：{len(mispointed_rows)} 行指着别人的文件（超过 {_MAX_MISPOINTED_ROWS}），"
              f"像是规则问题不是崩溃，这个文件夹不改指错的行：{out_dir}", file=sys.stderr)
        mispointed = set()

    changed = False
    reset_count = 0
    for vid, row in manifest_entries.items():
        for key, sub in (("relative_path", "transcripts"), ("speech_relative_path", "speech"), ("speech_en_relative_path", "speech")):
            rel = row.get(key)
            if not rel:
                continue
            if os.path.exists(os.path.join(out_dir, rel)):
                if (vid, key) not in mispointed:
                    continue
                # 文件在，但文件头的链接是另一行的（重编号被杀后互相指错）：当成路径不对，按链接另找
            entry_url = str((row.get("entry") or {}).get("url") or "").strip()
            found = url_to_path.get((vid, sub, key == "speech_en_relative_path")) or (entry_url and url_to_path.get((entry_url, sub, key == "speech_en_relative_path")))
            if found:
                row[key] = found
            else:
                row[key] = None
                if key == "relative_path":
                    row["ok"] = False
                    row["error"] = "产物文件缺失，已重置为待处理"
                    row["summary"] = None
                    reset_count += 1
            changed = True
    return changed, reset_count


def _prefer_original_manifest_paths(out_dir: str, manifest: dict) -> int:
    """旧版本在强制重跑时可能生成 ``xxx_2.md`` 并让 manifest 指向副本。

    如果同一个视频仍存在按稳定编号和标题生成的原始文件名，就把 manifest 路径纠正回
    原文件。这里只修正引用，不删除副本，避免擅自删除用户可能编辑过的文件。
    """
    from .pipeline import _extract_entry_id, sanitize_filename
    changed = 0
    for row in manifest.get("entries", {}).values():
        entry = row.get("entry") or {}
        rank = row.get("rank")
        title = entry.get("title")
        if not rank or not title:
            continue
        canonical_name = f"{int(rank):03d}_{sanitize_filename(title, 80)}.md"
        for key, subdir in (("relative_path", "transcripts"), ("speech_relative_path", "speech"), ("speech_en_relative_path", "speech")):
            canonical_rel = os.path.join(subdir, canonical_name[:-3] + "_EN.md" if key == "speech_en_relative_path" else canonical_name)
            canonical_path = os.path.join(out_dir, canonical_rel)
            current_rel = row.get(key)
            if current_rel == canonical_rel or not os.path.exists(canonical_path):
                continue
            # 确认这个规范文件确实属于同一个视频，防止同名文件被误绑定。
            try:
                with open(canonical_path, encoding="utf-8") as f:
                    head = f.read(2000)
            except OSError:
                continue
            m = _MD_VIDEO_LINK_RE.search(head)
            canonical_vid = _extract_entry_id(m.group(1)) if m else None
            if canonical_vid != entry.get("id"):
                continue
            row[key] = canonical_rel
            changed += 1
    return changed
