"""
笔记库扫描：把 Obsidian vault 里的 .md 文件整理成前端可勾选的树。

只读文件头部（4KB）取标题与日期，整库元数据缓存在缓存目录的 index.json（cache_dir()：core/paths 的
"notes2insight_cache"，迁移前是本目录下的 .cache，迁移后是 $SPARK_HOME/cache/notes2insight），
按 (路径, mtime, 大小) 判断是否需要重新解析，4700 篇笔记的二次扫描在 1 秒内完成。
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Iterable, Optional

APP_DIR = os.path.dirname(os.path.abspath(__file__))
# 测试用：设成路径就只用它（conftest 指到临时目录）。平时是 None，按 core/paths 每次现定位置。
CACHE_DIR: Optional[str] = None
INDEX_PATH: Optional[str] = None

# 库的位置由 core/vault.py 统一定义（支持 SPARK_VAULT 覆盖），这里只做转发。
# vault.py 可能先于 llm.py 被导入，所以这里也要自己把仓库根目录放进 import 路径。
import sys as _sys  # noqa: E402

_SPARK_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SPARK_ROOT not in _sys.path:
    _sys.path.insert(0, _SPARK_ROOT)

from core import atomic  # noqa: E402
from core import layout as core_layout  # noqa: E402
from core import output_layout  # noqa: E402
from core import paths as core_paths  # noqa: E402
from core import track_translate  # noqa: E402
from core.vault import vault_root as _vault_root  # noqa: E402

DEFAULT_VAULT = _vault_root()

# 这些目录不是笔记内容：Obsidian 配置、图片附件、版本控制、工具自身产物
EXCLUDE_DIRS = {
    ".obsidian", ".trash", ".git", ".cache", ".smart-env", ".space", "__pycache__",
    "images", "image", "assets", "attachments", "_resources",
}
EXCLUDE_NAMES = {"README.md", "Welcome.md"}
NOTE_TEXT_EXTS = (".md", ".markdown", ".txt")

HEAD_BYTES = 4096

# index.json 里按根目录存了好几份库的索引；几个线程同时扫不同的根目录时，
# 读-改-写要串起来，不然后写的会把先写的那个根目录冲掉。
_INDEX_LOCK = threading.Lock()
DATE_IN_NAME = re.compile(r"(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})")
FM_DATE = re.compile(r"^\s*(?:date|created|发布日期)\s*[:：]\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", re.M)
FM_TITLE = re.compile(r"^\s*title\s*[:：]\s*(.+)$", re.M)
MD_TITLE = re.compile(r"^#\s+(.+)$", re.M)
# 文档头的「- 发布日期：2026-11-19」（老文件还有「- 播出时间：」「- 发布：」），
# 新写法「- 发布时间：2026年11月19日，21:12（UTC+8）」（core/doctime.py），上一版的「- 发表时间：」也认
META_DATE = re.compile(r"^-\s*(?:发布日期|日期|发布时间|发表时间|播出时间|发布)\s*[:：]\s*([0-9]{4})(?:-|年)([0-9]{2})(?:-|月)([0-9]{2})", re.M)


def _read_head_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(HEAD_BYTES)
    except OSError:
        return b""


def _read_head(path: str) -> str:
    return _read_head_bytes(path).decode("utf-8", errors="replace")


def _chars_per_byte(raw: bytes) -> float:
    """按开头这几 KB 的实际字符数 / 字节数估整篇的字数：中文笔记约 1/3，英文接近 1。
    之前一律 bytes // 3，英文逐字稿的字数、调用次数估算都低估三倍。"""
    if not raw:
        return 1 / 3
    return len(raw.decode("utf-8", errors="replace")) / len(raw)


def _parse_head(path: str, fname: str) -> tuple[str, str]:
    """返回 (标题, 日期)。取不到就退回文件名 / 空串。"""
    head = _read_head(path)
    title = ""
    m = FM_TITLE.search(head)
    if m:
        title = m.group(1).strip().strip("\"'")
    if not title:
        m = MD_TITLE.search(head)
        if m:
            title = m.group(1).strip()
    if not title:
        title = os.path.splitext(fname)[0]

    date = ""
    m = FM_DATE.search(head)
    if m:
        date = m.group(1)
    else:
        m = META_DATE.search(head)
        if m:
            date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    if not date:
        m = DATE_IN_NAME.search(fname)
        if m:
            date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return title[:200], date


def note_titles(root: str, rels: Iterable[str]) -> dict[str, str]:
    """只读这几篇的开头取标题，不扫整个库（任务记录里补标题用，库再大也只碰这几个文件）。
    路径越出 root、不是笔记、读不到的直接跳过。"""
    root = os.path.realpath(os.path.expanduser(root))
    out: dict[str, str] = {}
    for rel in rels:
        full = os.path.realpath(os.path.join(root, rel))
        if os.path.commonpath([full, root]) != root or not full.lower().endswith(NOTE_TEXT_EXTS):
            continue
        if not os.path.isfile(full):
            continue
        try:
            out[rel] = _parse_head(full, os.path.basename(full))[0]
        except OSError:
            continue
    return out


def cache_dir() -> str:
    """笔记洞察的缓存目录（索引、摘要卡、检索记录都在里面）。"""
    return CACHE_DIR or core_paths.resolve("notes2insight_cache")


def index_path() -> str:
    return INDEX_PATH or os.path.join(cache_dir(), "index.json")


def _load_index() -> dict:
    try:
        with open(index_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_index(index: dict) -> None:
    # 上传/链接导入的临时目录也会被扫描、记进索引；目录清理掉之后这些记录就是
    # 纯垃圾，保存时顺手去掉，免得索引文件越攒越大。
    index = {root: v for root, v in index.items() if os.path.isdir(root)}
    try:
        path = index_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic.write_json(path, index)
    except OSError:
        pass


def _is_reports_root(path: str, root: str) -> bool:
    """path 是不是笔记库 root 的新布局报告根（Spark/报告）。老布局或不是库根就不是。"""
    if not output_layout.is_new_layout(root):
        return False
    return os.path.realpath(path) == os.path.realpath(os.path.join(root, *output_layout.REPORTS_REL.split("/")))


def report_scan_dir(output_dir: str, root: str = "") -> str:
    """列已有报告、读近期报告用的目录。输出目录就是新布局的报告根（Spark/报告）时，报告在里面的「洞察分析」，
    不扫简报和复盘；别的情况（老布局的 output/、用户另指的目录）原样返回。"""
    root = root or _vault_root()
    if output_dir and _is_reports_root(output_dir, root):
        return os.path.join(output_dir, output_layout.INSIGHT_DIR)
    return output_dir


def search_exclusions(root: str, output_dir: str):
    """检索时排除的文件夹（相对库根，同 scan 的 folder）：空串、一个文件夹，或几个文件夹的元组。
    输出目录在库里就排除它（自己生成的报告不当素材）；输出目录是新布局的报告根时，只排除里面的
    洞察分析和复盘，信息简报留着当素材（docs/output目录整理方案.md §6 第 2 条）。输出目录不在库里：不排除。"""
    root = os.path.realpath(os.path.abspath(os.path.expanduser(root)))
    out = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    if out != root and not out.startswith(root + os.sep):
        return ""
    rel = os.path.relpath(out, root).replace(os.sep, "/")
    if rel == ".":
        return ""
    if _is_reports_root(out, root):
        return (f"{rel}/{output_layout.INSIGHT_DIR}", f"{rel}/{output_layout.REVIEW_DIR}")
    return rel


def is_excluded(folder: str, exclude) -> bool:
    """folder 在不在要排除的文件夹里（exclude 是 search_exclusions 的结果，或老的单个字符串）。"""
    ex = (exclude,) if isinstance(exclude, str) else tuple(exclude or ())
    return any(e and (folder == e or folder.startswith(e + "/")) for e in ex)


def scan(root: str, *, use_cache: bool = True) -> list[dict]:
    """扫描笔记库，返回按路径排序的笔记列表。"""
    root = os.path.abspath(os.path.expanduser(root))
    if not os.path.isdir(root):
        raise FileNotFoundError(f"笔记库目录不存在：{root}")

    cache = _load_index() if use_cache else {}
    cache_for_root = cache.get(root, {}) if isinstance(cache.get(root), dict) else {}
    fresh: dict[str, dict] = {}
    notes: list[dict] = []

    for dirpath, dirnames, filenames in os.walk(root):
        # 保险箱（Spark/保险箱/）不读（docs/方案-保险箱.md §6）
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS and not d.startswith(".")
                       and not core_layout.in_vault_dir(os.path.join(dirpath, d))]
        for fname in filenames:
            if not fname.lower().endswith(".md") or fname in EXCLUDE_NAMES:
                continue
            full = os.path.join(dirpath, fname)
            if os.path.islink(full):
                continue   # read_note 按真实路径校验，指到库外的软链读不了；列表里也别列出来
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root)
            key = f"{st.st_mtime_ns}:{st.st_size}"
            cached = cache_for_root.get(rel)
            if cached and cached.get("key") == key and "ratio" in cached:
                title, date, ratio = cached["title"], cached["date"], cached["ratio"]
            else:
                title, date = _parse_head(full, fname)
                ratio = _chars_per_byte(_read_head_bytes(full))
            fresh[rel] = {"key": key, "title": title, "date": date, "ratio": ratio}
            folder = os.path.dirname(rel) or "."
            notes.append({
                "path": rel,
                "folder": folder,
                "name": fname,
                "title": title,
                "date": date,
                "bytes": st.st_size,
                # 按开头采样的字符/字节比估整篇字数（中文约 1/3，英文接近 1），供估算规模和调用次数
                "chars": int(st.st_size * ratio),
                "mtime": int(st.st_mtime),
            })

    with _INDEX_LOCK:
        # 重新读一遍再合并：扫描这段时间里别的线程可能已经写进了别的根目录
        # use_cache=False 只是这个根目录不用旧缓存，别的根目录的记录要留着。
        latest = _load_index()
        latest[root] = fresh
        _save_index(latest)
    notes.sort(key=lambda n: (n["folder"], n["name"]))
    return notes


def folder_tree(notes: Iterable[dict]) -> list[dict]:
    """按文件夹汇总，供前端渲染可折叠分组。"""
    groups: dict[str, dict] = {}
    for n in notes:
        g = groups.setdefault(n["folder"], {"folder": n["folder"], "count": 0, "bytes": 0})
        g["count"] += 1
        g["bytes"] += n["bytes"]
    return sorted(groups.values(), key=lambda g: g["folder"])


def read_note(root: str, rel: str, *, max_chars: Optional[int] = None) -> str:
    """读取一篇笔记正文；rel 必须落在 root 内，防止路径穿越。"""
    root = os.path.realpath(os.path.expanduser(root))
    full = os.path.realpath(os.path.join(root, rel))
    if os.path.commonpath([full, root]) != root:
        raise ValueError(f"非法的笔记路径：{rel}")
    # root 是前端传来的（可以是任意目录），只靠"在 root 里面"挡不住读 key 文件
    # 之类的非笔记文件——笔记只可能是这几种文本格式。
    if not full.lower().endswith(NOTE_TEXT_EXTS):
        raise ValueError(f"只能读取笔记文件（{' '.join(NOTE_TEXT_EXTS)}）：{rel}")
    if core_layout.in_vault_dir(full):
        raise ValueError(f"保险箱里的不读：{rel}")
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    # 信息文章带译文的（core/track_translate.py）：检索、打分、写报告都只读原文，跟没译以前读到的一样，
    # 不让同一段内容中英各算一遍
    text = track_translate.original_only_if_article(os.path.relpath(full, root).replace(os.sep, "/"), text)
    if max_chars and len(text) > max_chars:
        text = text[:max_chars]
    return text
