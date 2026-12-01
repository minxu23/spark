"""
笔记库分层搬家（一次性工具，方案见 docs/笔记库分层方案.md §5）。默认只出计划，加 --apply 才动手。

    python3 tools/relayout_vault.py [--vault <笔记库根目录>] [--apply] [--json]
        [--no-server-check] [--trash-dir <试跑用>] [--skip-search-index] [--undo <snapshot 文件夹>]

对照表由 tools/vault_layout_inventory.build_map 从磁盘现算（两个工具共用 RENAMES / TRASH）：
Spark/<节目> → 会议/<会议> 或 播客/<节目>（按处理记录的 content_type）；RENAMES 里的顺带改名；
信息跟进 → 信息；TRASH（根目录 a16z）进 macOS 废纸篓（已经不在了算「已经进过废纸篓」，不算错）。

计划（只读，不拿锁，不写任何文件）列出：每一步要做几处、撞名、不能动手的问题（有就退出码 1）、链接改写的样例。

不能动手（blocker）：
- 新位置已经有东西；两个旧文件夹落到同一个新位置；旧文件夹和新位置都不在；文件夹没有能读的处理记录。
- 进废纸篓的那份：有条目在 信息跟进/a16z 里找不到（按条目 id 或原文链接）；文件里有用户写的东西（划线、批注、
  读后感、starred/later/pinned）；有订阅或待续跑的会议指向它。
- 处理记录里的相对路径跑出了它的文件夹（搬走以后会断）。
- 改名节目的主页 <新名>.md 已经有了。
- Spark 服务（127.0.0.1:8760/api/activity）必须停着：只有连不上（ConnectionRefused）才放行；服务开着、超时、
  HTTP 错、回答格式不对都不动手。--apply、--undo 时才问，出计划不问。

--apply（在锁里做，每做一步先往撤回记录里记一笔；中途出错倒着撤回，笔记库和订阅回到动手前）：
 拿锁：笔记库同步锁（core/sync_lock）、每个要搬的文件夹（旧、新位置）的处理记录锁、订阅列表锁、
 待续跑会议锁、取名对照表锁。拿到后再问一次服务、再算一遍计划，跟锁外算的不一样就停。
 1. 根目录 a16z 进 macOS 废纸篓（~/.Trash，同 core/remote_tasks._to_trash 的取名；先记目标路径再挪；不永久删除）。
 2. 建 会议/、播客/，逐个 os.rename 旧文件夹到新位置，最后 信息跟进 → 信息。
 3. 改名节目的主页 <旧名>.md → <新名>.md，一级标题换新名。
 4. 改链接（docs §4）：[[旧名]]（含 |别名、#标题、\\| 表格写法、.md）→ [[新名]]；[[Spark/…]]、[[旧名/…]] 带路径的；
    相对写法的 Markdown 链接（换了层级以后断的才改）；obsidian://open?…&file=Spark%2F… ；
    output/ 和 .canvas/.base 里写的 Spark/<旧名>/… 文字。还能打开的链接不碰。
 5. 订阅：在订阅列表锁里改 folder（output_dir 在搬走的文件夹里才改），名字等于改名文件夹旧名的 3 条改 name。
 6. 待续跑会议（state/pending_meetings.json）：path、config.output_dir、改名会议的 summit_title，键按新 realpath 重算。
 7. 取名对照表（state/show-names.json）：值里的旧文件夹换新位置。
 8. 剪藏、论文的 .edits.json（修改记录、墓碑和墓碑记着的图片）、.renames.json（rewritten、renames、images）按新路径改键。
 9. 写别名表 SPARK_HOME/state/vault-moves.json 和 Spark/.moves.json（core/vault_moves 的格式；
    rewritten 记这次改过内容的每个文件改前、改后的 SHA-256，改前还带上它原来能认的旧指纹）。
 收尾（放开锁后；出错不撤回，重跑同一条命令会补做，每步都能重复跑）：
 - Spark/.tags.json 的 docs、sources 改键；Spark/.related.json 改键和每条的 p（不调模型，不重算）。
 - 全文索引（SPARK_HOME/search-index.sqlite）刷新一次（改名按删加处理）；--skip-search-index 跳过。
 - 数据线暂存（SPARK_HOME/cable-staging/vault）删空文件夹。
 - 打印核对结果（docs §6 的自动部分）。
 阅读记录不改（读时按别名表换，core/readlog）；不碰 .obsidian/；不调模型；不动处理记录内容。

撤回记录：SPARK_HOME/migrate-snapshots/relayout-<时间>/（plan.json 对照表、journal.jsonl 每一步、files/ 改前的原文、
state.json 做到哪一步）。断电、强行停下以后重跑 --apply：找到这个库没做完的那一份，按它的对照表接着做
（已经在新位置的算搬过）。--undo <snapshot 路径或名字> 按 journal 倒着撤回全部（只在服务没开时允许）：
文件的当前内容等于搬家写进去的那版才恢复；搬家后又改过的不动，最后列出来交给人处理；新旧两处都在的也列出来。
断电留下的临时文件（<文件名>.relayout-<hex>.tmp）在重跑、撤回时清掉。代码块、行内代码里的链接不改。
"""

from __future__ import annotations

import argparse
import hashlib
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

from core import manifest as core_manifest, paths, vault  # noqa: E402
from core import vault_moves  # noqa: E402
from tools import merge_show_folders as msf  # noqa: E402
from tools import vault_layout_inventory as inv  # noqa: E402

SPARK = vault.SPARK_DIRNAME
OUTPUT = vault.REPORTS_DIRNAME
TRACK_OLD, TRACK_NEW = inv.TRACK_OLD, inv.TRACK_NEW
CONTAINERS = (inv.SUMMIT_DIR, inv.SERIES_DIR)
LINK_EXTS = inv.LINK_EXTS
TEXT_PATH_EXTS = (".canvas", ".base")      # 这两种在哪都按文字换 Spark/<旧名>/（Obsidian 按库路径记文件）
SNAP_PREFIX = "relayout-"
SAMPLE_MAX = 12
STATE_FILES = ("subscriptions", "pending_meetings")

_WIKI = re.compile(r"(!?)\[\[([^\[\]\n]+?)\]\]")
_MDLINK = re.compile(r"(!?\[[^\]\n]*\])\((<[^>\n]+>|[^)\s]+)((?:\s+\"[^\"\n]*\")?)\)")
_OBS_URI = re.compile(r"(obsidian://open\?(?:[^\"'\s<>)]*?(?:&amp;|&))?file=)([^\"'&\s<>)#]+)")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_JS_SAFE = "-_.!~*'()"                    # encodeURIComponent 不编码的字符（Obsidian 拼 obsidian:// 用它）

# 测试用：设成一个函数，每一步做完调一次 FAIL_HOOK(步骤名)，抛错就模拟中途出错
FAIL_HOOK: Optional[Callable[[str], None]] = None


class RelayoutError(RuntimeError):
    pass


class _Crash(BaseException):
    """测试用：模拟断电（不撤回，直接停下）。"""


# ---------------------------------------------------------------- 小工具

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


TMP_MARK = ".relayout-"          # 本工具的临时文件：<文件名>.relayout-<32 位 hex>.tmp
_TMP_RE = re.compile(r"\.relayout-[0-9a-f]{32}\.tmp\Z")


def _fsync_dir(d: str) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_bytes(path: str, data: bytes) -> None:
    """原子写：同目录临时文件再 os.replace，再 fsync 目录。权限照原文件。"""
    tmp = f"{path}{TMP_MARK}{uuid.uuid4().hex}.tmp"
    mode = None
    try:
        mode = os.stat(path).st_mode & 0o7777
    except OSError:
        pass
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        _fsync_dir(os.path.dirname(path) or ".")
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _clean_tmps(paths) -> int:
    """断电时 _write_bytes 留下的临时文件：只清这些文件旁边、名字是 <文件名>.relayout-<hex>.tmp 的。"""
    n = 0
    for path in set(paths):
        d, base = os.path.split(path)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if name.startswith(base) and _TMP_RE.fullmatch(name[len(base):]):
                try:
                    os.remove(os.path.join(d, name))
                    n += 1
                except OSError:
                    pass
    return n


def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _dumps(data, indent=1) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=indent).encode("utf-8")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _checkpoint(step: str) -> None:
    if FAIL_HOOK is not None:
        FAIL_HOOK(step)


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


# ---------------------------------------------------------------- 路径对照

class PathMap:
    """旧路径 → 新路径（相对笔记库，「Spark/…」）。prefixes 按最长匹配；files 是单个文件的改名（改名节目的主页）。"""

    def __init__(self, prefixes: dict, files: dict):
        self.prefixes = dict(prefixes)
        self.files = dict(files)
        self.rprefixes = {v: k for k, v in self.prefixes.items()}
        self.rfiles = {v: k for k, v in self.files.items()}

    @staticmethod
    def _apply(rel: str, files: dict, prefixes: dict) -> str:
        if not isinstance(rel, str) or not rel:
            return rel
        if rel in files:
            return files[rel]
        best = None
        for p in prefixes:
            if (rel.startswith(p) or rel + "/" == p) and (best is None or len(p) > len(best)):
                best = p
        if best is None:
            return rel
        new = prefixes[best]
        return new[:-1] if rel + "/" == best else new + rel[len(best):]

    def fwd(self, rel: str) -> str:
        return self._apply(rel, self.files, self.prefixes)

    def rev(self, rel: str) -> str:
        return self._apply(rel, self.rfiles, self.rprefixes)

    def fwd_spark(self, rel: str) -> str:
        """相对 Spark/ 的写法（.tags.json、.related.json、show-names 用的）。"""
        if not isinstance(rel, str) or not rel:
            return rel
        new = self.fwd(f"{SPARK}/{rel}")
        return new[len(SPARK) + 1:] if new.startswith(SPARK + "/") else rel


def _top_dirs(spark_dir: str) -> list[str]:
    try:
        return sorted(n for n in os.listdir(spark_dir)
                      if not n.startswith(".") and os.path.isdir(os.path.join(spark_dir, n)))
    except OSError:
        return []


# ---------------------------------------------------------------- 撤回记录（snapshot）

def snapshots_dir() -> str:
    return os.path.join(paths.spark_home(), "migrate-snapshots")


def _snap_state(snap: str) -> dict:
    return _load_json(os.path.join(snap, "state.json"), {}) or {}


def _set_state(snap: str, **kw) -> None:
    st = _snap_state(snap)
    st.update(kw, updated_at=_now())
    _write_bytes(os.path.join(snap, "state.json"), _dumps(st))


def find_resumable(vault_root: str) -> Optional[str]:
    """这个库上一次没做完（started、locked_done）的 snapshot；没有是 None。"""
    root = snapshots_dir()
    try:
        names = sorted((n for n in os.listdir(root) if n.startswith(SNAP_PREFIX)), reverse=True)
    except OSError:
        return None
    want = os.path.realpath(vault_root)
    for n in names:
        snap = os.path.join(root, n)
        st = _snap_state(snap)
        plan = _load_json(os.path.join(snap, "plan.json"), {}) or {}
        if plan.get("vault_root") != want:
            continue
        if st.get("phase") in ("started", "locked_done"):
            return snap
        return None   # 这个库最近的一次已经做完、撤回了：不往更早的找
    return None


class Journal:
    """journal.jsonl：每一步先记一笔（带撤回需要的数据），再做。undo 的每一种都能重复做、也能对没做成的那一步做（不出错）。"""

    def __init__(self, snap: str, run: int):
        self.snap = snap
        self.run = run
        self.path = os.path.join(snap, "journal.jsonl")
        os.makedirs(os.path.join(snap, "files"), exist_ok=True)

    def add(self, rec: dict) -> dict:
        rec = dict(rec, run=self.run, n=uuid.uuid4().hex[:12])
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return rec

    def backup(self, data: Optional[bytes]) -> Optional[str]:
        if data is None:
            return None
        name = uuid.uuid4().hex
        with open(os.path.join(self.snap, "files", name), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        return name

    def write(self, path: str, data: bytes, *, kind: str, vrel: str = "", chain: tuple = ()) -> None:
        """改写一个文件：先存原文、记一笔，再原子写。kind=content 的会进别名表的 rewritten。"""
        old = _read_bytes(path)
        self.add({"op": "write", "path": path, "backup": self.backup(old), "kind": kind, "vrel": vrel,
                  "before": _sha(old) if old is not None else None, "after": _sha(data),
                  "chain": list(chain)})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write_bytes(path, data)

    def records(self, run: Optional[int] = None) -> list[dict]:
        out = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue   # 断电时写了一半的最后一行
                    if isinstance(r, dict) and (run is None or r.get("run") == run):
                        out.append(r)
        except OSError:
            pass
        return out


class Kept(RelayoutError):
    """撤回时这个文件在搬家以后又被改过（或者新旧两处都在）：不动它，交给人处理。"""

    def __init__(self, msg: str, path: str = ""):
        super().__init__(msg)
        self.path = path


def _undo_one(snap: str, r: dict) -> None:
    op = r.get("op")
    if op in ("rename", "trash"):
        src, dst = r["src"], r.get("dst")
        if not dst:
            return   # 老写法的意图记录，没有目标路径
        has_src, has_dst = os.path.lexists(src), os.path.lexists(dst)
        if has_dst and not has_src:
            (shutil.move if op == "trash" else os.rename)(dst, src)
        elif has_src and has_dst:
            raise Kept(f"{src} 和 {dst} 都在，不知道留哪个，没动")
        elif not has_src and not has_dst:
            raise Kept(f"{src} 和 {dst} 都不在了，没法挪回")
        # 只有 src 在：这一步没做成（或者已经撤回过），不用动
    elif op == "trashed":
        return   # 早先的写法：trash 记录已经带着目标路径
    elif op == "mkdir":
        try:
            os.rmdir(r["path"])
        except FileNotFoundError:
            pass
        except OSError:
            if os.listdir(r["path"]):
                raise Kept(f"{r['path']} 不是空的（里面多了东西），没拆")
    elif op == "write":
        path = r["path"]
        cur = _read_bytes(path)
        cur_sha = _sha(cur) if cur is not None else None
        if cur_sha == r.get("before"):
            return   # 还是改之前那版：这一步没做成，或者已经撤回过
        if cur_sha != r.get("after"):
            raise Kept(f"{path} 在搬家以后又改过（或删了），没动；请手工处理", path)
        if r.get("backup"):
            with open(os.path.join(snap, "files", r["backup"]), "rb") as f:
                _write_bytes(path, f.read())
        else:
            os.remove(path)


def undo_records(snap: str, records: list[dict]) -> list[str]:
    """倒着撤回；撤不成、或者搬家后又被改过的记下来，接着撤别的。返回没撤的说明。"""
    _clean_tmps(r["path"] for r in records if r.get("op") == "write" and r.get("path"))
    failed = []
    kept_at: list = []
    for r in reversed(records):
        try:
            _undo_one(snap, r)
        except Kept as e:
            failed.append(str(e))
            kept_at.append((len(failed) - 1, e.path))
        except Exception as e:  # noqa: BLE001
            failed.append(f"{r.get('op')} {r.get('path') or r.get('src')}：{type(e).__name__}: {e}")
    # 没动的文件所在的文件夹后来挪回了旧位置：写上它现在在哪
    renames = [(r["src"], r["dst"]) for r in records if r.get("op") == "rename" and r.get("dst")]
    for i, path in kept_at:
        if not path or os.path.lexists(path):
            continue
        for src, dst in renames:
            if (path == dst or path.startswith(dst + os.sep)) and os.path.lexists(src + path[len(dst):]):
                failed[i] += f"（文件夹已挪回，现在在 {src + path[len(dst):]}）"
                break
    return failed


# ---------------------------------------------------------------- 计划：对照表

def _saved_moves(snap: Optional[str]) -> dict:
    return (_load_json(os.path.join(snap, "plan.json"), {}) or {}) if snap else {}


def build_moves(spark_dir: str, saved: Optional[dict] = None) -> dict:
    """对照表 + 每一条现在的状态。saved：上一次没做完时存下的对照表（plan.json），按它接着做，
    再补上这次新冒出来的根目录文件夹。"""
    base = inv.build_map(spark_dir)
    blockers = [p for p in base["problems"] if not p.startswith("撞名")]
    notes = list(base["notes"])
    moves = [dict(m) for m in (saved or {}).get("moves") or []]
    known = {m["from"] for m in moves}
    for m in base["moves"]:
        if m["from"] not in known:
            moves.append(dict(m))
    trash_names = list(dict.fromkeys(list((saved or {}).get("trash_names") or []) + list(inv.TRASH)))
    targets = Counter(m["to"] for m in moves)
    for m in moves:
        src, dst = os.path.join(spark_dir, m["from"]), os.path.join(spark_dir, m["to"])
        has_src, has_dst = os.path.lexists(src), os.path.lexists(dst)
        if targets[m["to"]] > 1:
            m["state"] = "collision"
            blockers.append(f"撞名：好几个文件夹都要搬到 {m['to']}")
        elif has_src and not has_dst:
            m["state"] = "move"
        elif has_dst and not has_src:
            m["state"] = "already"
        elif has_src and has_dst:
            m["state"] = "collision"
            blockers.append(f"撞名：{m['to']} 已经有了（{m['from']} 也还在）")
        else:
            m["state"] = "missing"
            blockers.append(f"{m['from']} 和 {m['to']} 都不在")
    # 信息跟进放最后（docs §5 第 3 步）
    moves.sort(key=lambda m: (m["kind"] == "track", m["from"]))
    trash = []
    for t in trash_names:
        full = os.path.join(spark_dir, t)
        trash.append({"name": t, "state": "trash" if os.path.lexists(full) else "gone"})
        if not os.path.lexists(full):
            notes.append(f"{t} 已经不在 Spark/ 根目录（已经进过废纸篓），跳过")
    prefixes = {f"{SPARK}/{m['from']}/": f"{SPARK}/{m['to']}/" for m in moves}
    return {"moves": moves, "trash": trash, "prefixes": prefixes, "blockers": blockers, "notes": notes,
            "trash_names": trash_names}


def _home_renames(spark_dir: str, moves: list[dict]) -> tuple[list[dict], dict, list[str]]:
    """改了名的节目文件夹：主页 <旧名>.md → <新名>.md。返回 (清单, 文件对照, 不能动手)。"""
    out, files, blockers = [], {}, []
    for m in moves:
        if m["kind"] == "track":
            continue
        old_name, new_name = m["from"].split("/")[-1], m["to"].split("/")[-1]
        if old_name == new_name:
            continue
        old_rel = f"{SPARK}/{m['from']}/{old_name}.md"
        new_rel = f"{SPARK}/{m['to']}/{new_name}.md"
        here_old = os.path.join(spark_dir, m["from"] if m["state"] == "move" else m["to"], old_name + ".md")
        here_new = os.path.join(spark_dir, m["from"] if m["state"] == "move" else m["to"], new_name + ".md")
        if os.path.isfile(here_old) and os.path.lexists(here_new):
            blockers.append(f"{m['to']} 的主页 {new_name}.md 已经有了，跟 {old_name}.md 撞名")
            continue
        if os.path.isfile(here_old):
            state = "rename"
        elif os.path.isfile(here_new):
            state = "already"
        else:
            continue   # 没有主页：[[旧名]] 本来就指不到它，不改
        files[old_rel] = new_rel
        out.append({"from": old_rel, "to": new_rel, "old_name": old_name, "new_name": new_name, "state": state})
    return out, files, blockers


def _manifest_files(folder: str) -> list[str]:
    out = []
    for here, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        if ".manifest.json" in files:
            out.append(here)
    return out


def check_manifests(spark_dir: str, moves: list[dict]) -> list[str]:
    """要搬的文件夹（含 信息跟进 下每个订阅、会议下的专题）里，处理记录的相对路径都没跑出它自己的文件夹。"""
    blockers = []
    for m in moves:
        if m["state"] != "move":
            continue
        for folder in _manifest_files(os.path.join(spark_dir, m["from"])):
            try:
                man = core_manifest.load(folder)
            except core_manifest.ManifestCorrupt as e:
                blockers.append(f"{os.path.relpath(folder, spark_dir)} 的处理记录读不出来：{e}")
                continue
            for eid, row in (man.get("entries") or {}).items():
                if not isinstance(row, dict):
                    continue
                for rel in msf.row_files(row):
                    if os.path.isabs(rel) or not msf.inside(folder, rel):
                        blockers.append(f"{os.path.relpath(folder, spark_dir)} 里条目 {eid} 的路径跑出了文件夹：{rel}")
    return blockers


def check_trash(spark_dir: str, trash: list[dict], subs: list[dict], pending: dict) -> list[str]:
    blockers = []
    live = {t["name"] for t in trash if t["state"] == "trash"}
    if not live:
        return blockers
    for d in inv.check_duplicates(spark_dir):
        if d["folder"] in live and d["missing"]:
            blockers.append(f"{d['folder']} 有 {len(d['missing'])} 条在 {d['duplicate_of']} 里找不到："
                            + "、".join(d["missing"][:10]))
    for t in live:
        full = os.path.join(spark_dir, t)
        if not os.path.isfile(os.path.join(full, ".manifest.json")):
            blockers.append(f"{t} 没有处理记录，核对不了是不是重复")
        marks = 0
        for here, dirs, files in os.walk(full):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                if fn.endswith(".md"):
                    marks += msf.user_marks(msf._read(os.path.join(here, fn)))
        if marks:
            blockers.append(f"{t} 里有 {marks} 处用户写的东西（划线/批注/读后感/星标/稍后再读），先手动挪走")
        real = os.path.realpath(full)
        for sub in subs:
            f = sub.get("folder")
            if isinstance(f, str) and f and (os.path.realpath(f) == real or os.path.realpath(f).startswith(real + os.sep)):
                blockers.append(f"订阅「{sub.get('name')}」指向要进废纸篓的 {t}")
        for rec in pending.values():
            p = (rec or {}).get("path") if isinstance(rec, dict) else None
            if isinstance(p, str) and (os.path.realpath(p) == real or os.path.realpath(p).startswith(real + os.sep)):
                blockers.append(f"待续跑的会议 {p} 在要进废纸篓的 {t} 里")
    return blockers


# ---------------------------------------------------------------- 计划：订阅、待续跑会议、取名对照表

def _abs_map(pm: PathMap, spark_real: str, spark_dir: str, p: str) -> str:
    """笔记库里的绝对路径换新位置；不在 Spark/ 下、没换的原样返回。"""
    if not isinstance(p, str) or not p:
        return p
    for base in (spark_dir, spark_real):
        try:
            rel = os.path.relpath(os.path.abspath(p), base)
        except ValueError:
            continue
        if rel == "." or rel.startswith(".."):
            continue
        rel = rel.replace(os.sep, "/")
        new = pm.fwd_spark(rel)
        if new != rel:
            return os.path.join(base, *new.split("/"))
        return p
    return p


def subscription_changes(items: list[dict], pm: PathMap, spark_dir: str, renamed: dict) -> list[dict]:
    """每条订阅要改成什么：folder（以及在搬走文件夹里的 output_dir）；podcast 订阅名字等于改名文件夹的旧名时改 name。
    podcast 订阅指向根目录还没有的文件夹（还没收到过东西）：改到 播客/<名>。"""
    real = os.path.realpath(spark_dir)
    out = []
    for it in items:
        folder = it.get("folder") or ""
        new_folder = _abs_map(pm, real, spark_dir, folder)
        if new_folder == folder and it.get("kind") == "podcast" and folder:
            rel = os.path.relpath(os.path.abspath(folder), spark_dir)
            if "/" not in rel and not rel.startswith("..") and rel not in (*CONTAINERS, TRACK_NEW, TRACK_OLD, *inv.FIXED_KEEP) \
                    and not os.path.lexists(folder):
                new_folder = os.path.join(spark_dir, inv.SERIES_DIR, rel)
        od = it.get("output_dir") or ""
        new_od = _abs_map(pm, real, spark_dir, od)
        name = it.get("name")
        new_name = name
        old_base = os.path.basename(os.path.normpath(folder)) if folder else ""
        if it.get("kind") == "podcast" and old_base in renamed and name == old_base \
                and os.path.basename(os.path.normpath(new_folder)) == renamed[old_base]:
            new_name = renamed[old_base]
        if new_folder != folder or new_od != od or new_name != name:
            out.append({"id": it.get("id"), "kind": it.get("kind"), "name": name, "name_to": new_name,
                        "folder": folder, "folder_to": new_folder, "output_dir": od, "output_dir_to": new_od})
    return out


def _pending_key(path: str) -> str:
    return hashlib.sha256(os.path.realpath(path).encode()).hexdigest()[:24]   # 同 apps/summit2md/pending_tasks.key


def pending_changes(records: dict, pm: PathMap, spark_dir: str, renamed: dict) -> tuple[dict, int, list[str]]:
    """改好的待续跑会议表、改了几条、注意。键按新 realpath 重算；新键已经有一条时留更新的那条。"""
    real = os.path.realpath(spark_dir)
    out: dict = {}
    changed = 0
    notes = []
    for k, rec in records.items():
        if not isinstance(rec, dict) or not isinstance(rec.get("path"), str):
            out[k] = rec
            continue
        p = rec["path"]
        new_p = _abs_map(pm, real, spark_dir, p)
        if new_p == p:
            if k in out:
                notes.append(f"待续跑会议 {p} 跟搬过来的一条撞键，留更新的那条")
                if (out[k].get("updated_at") or 0) >= (rec.get("updated_at") or 0):
                    continue
            out[k] = rec
            continue
        new_rec = dict(rec, path=os.path.realpath(new_p))
        cfg = rec.get("config")
        if isinstance(cfg, dict):
            cfg = dict(cfg)
            od = cfg.get("output_dir")
            if isinstance(od, str) and od:
                mapped = _abs_map(pm, real, spark_dir, od)
                if mapped != od:
                    cfg["output_dir"] = mapped
                elif os.path.normpath(od) in (os.path.normpath(os.path.dirname(p)),):
                    cfg["output_dir"] = os.path.dirname(new_rec["path"])
            old_base, new_base = os.path.basename(p), os.path.basename(new_rec["path"])
            if old_base in renamed and renamed[old_base] == new_base and cfg.get("summit_title") == old_base:
                cfg["summit_title"] = new_base
            new_rec["config"] = cfg
        nk = _pending_key(new_rec["path"])
        if nk in out and (out[nk].get("updated_at") or 0) >= (new_rec.get("updated_at") or 0):
            notes.append(f"待续跑会议 {new_rec['path']} 新位置已经有一条更新的，旧位置那条不留")
        else:
            out[nk] = new_rec
        changed += 1
    return out, changed, notes


def show_names_changes(table: dict, pm: PathMap, renamed: dict) -> tuple[dict, int]:
    out, n = {}, 0
    for k, v in table.items():
        nv = v
        if isinstance(v, str) and v:
            nv = pm.fwd_spark(v.strip("/"))
            if nv == v.strip("/"):
                parts = v.strip("/").split("/")
                if parts[-1] in renamed:
                    parts[-1] = renamed[parts[-1]]
                    nv = "/".join(parts)
                else:
                    nv = v
        if nv != v:
            n += 1
        out[k] = nv
    return out, n


# ---------------------------------------------------------------- 计划：剪藏修改记录、迁移记录

def _clip_dirs() -> tuple:
    from core import clips
    return clips.CLIP_DIRS


def edits_changes(raw, pm: PathMap) -> tuple[Optional[dict], dict]:
    """.edits.json 改键、墓碑记着的图片换新路径。返回 (新表或 None=不用改, 计数)。"""
    if not isinstance(raw, dict):
        return None, {}
    c = Counter()
    out: dict = {}
    for k, v in raw.items():
        nk = pm.fwd(k) if isinstance(k, str) else k
        entries = v
        if isinstance(v, list):
            entries = []
            for e in v:
                if isinstance(e, dict) and isinstance(e.get("images"), list):
                    imgs = [pm.fwd(i) if isinstance(i, str) else i for i in e["images"]]
                    if imgs != e["images"]:
                        c["images"] += sum(1 for a, b in zip(imgs, e["images"]) if a != b)
                        e = dict(e, images=imgs)
                entries.append(e)
        if nk != k:
            c["keys"] += 1
            if "deleted" in json.dumps(entries):
                c["tombstones"] += sum(1 for e in entries if isinstance(e, dict) and "deleted" in e)
        if nk in out and isinstance(out[nk], list) and isinstance(entries, list):
            out[nk] = out[nk] + entries
        else:
            out[nk] = entries
    return (out if c else None), dict(c)


def renames_changes(raw, pm: PathMap) -> tuple[Optional[dict], dict]:
    """.renames.json（迁移记录）：renames 两边、rewritten 的键、images 两边换新路径。早先整个文件是 {旧: 新} 的也认。"""
    if not isinstance(raw, dict):
        return None, {}
    c = Counter()
    structured = "renames" in raw or "rewritten" in raw
    out = dict(raw)

    def remap(d: dict, keys: bool, vals: bool, label: str) -> dict:
        res = {}
        for k, v in d.items():
            nk = pm.fwd(k) if keys and isinstance(k, str) else k
            nv = pm.fwd(v) if vals and isinstance(v, str) else v
            if nk != k or nv != v:
                c[label] += 1
            res[nk] = nv
        return res

    if structured:
        if isinstance(raw.get("renames"), dict):
            out["renames"] = remap(raw["renames"], True, True, "renames")
        if isinstance(raw.get("rewritten"), dict):
            out["rewritten"] = remap(raw["rewritten"], True, False, "rewritten")
        if isinstance(raw.get("images"), dict):
            out["images"] = remap(raw["images"], True, True, "images")
    else:
        out = remap(raw, True, True, "renames")
    return (out if c else None), dict(c)


# ---------------------------------------------------------------- 计划：链接改写

class LinkCtx:
    def __init__(self, vault_root: str, pm: PathMap, homes: dict, old_tops: list[str], skip_tops: set[str]):
        self.root = vault_root
        self.pm = pm
        self.homes = homes                    # 旧主页名 → 新主页名（主页确实在、确实改名）
        self.skip_tops = skip_tops            # 进废纸篓的根目录文件夹：不改它里面的，也不改指向它的
        alt = "|".join(re.escape(o) for o in sorted(old_tops, key=len, reverse=True))
        homes_alt = "|".join(re.escape(os.path.basename(k)[:-3]) for k in sorted(pm.files, key=len, reverse=True)
                             if k.endswith(".md"))
        home_grp = r"(/(?:" + homes_alt + r")\.md)?" if homes_alt else r"()"
        self.text_pat = re.compile(r"(?<![\w%/])" + re.escape(SPARK) + r"/(" + alt + r")" + home_grp
                                   + r"(?=[/\])|#\"'<>\s,;*`、，。；：）】」]|$)") if alt else None
        self.tops = {o: pm.fwd(f"{SPARK}/{o}/")[len(SPARK) + 1:-1] for o in old_tops}

    def exists_old(self, rel: str) -> bool:
        """rel 是旧布局里的路径：现在在旧位置，或者已经搬到新位置。"""
        if os.path.lexists(os.path.join(self.root, rel)):
            return True
        new = self.pm.fwd(rel)
        return new != rel and os.path.lexists(os.path.join(self.root, new))

    def exists_new(self, rel: str) -> bool:
        if os.path.lexists(os.path.join(self.root, rel)):
            return True
        old = self.pm.rev(rel)
        return old != rel and os.path.lexists(os.path.join(self.root, old))

    def skipped(self, rel: str) -> bool:
        return any(rel == f"{SPARK}/{t}" or rel.startswith(f"{SPARK}/{t}/") for t in self.skip_tops)


def _split_target(inner: str) -> tuple[str, str]:
    """[[...]] 里面：目标和后面的 #标题、|别名（含表格里转义的 \\|）。"""
    idx = len(inner)
    for sep in ("\\|", "|", "#"):
        i = inner.find(sep)
        if 0 <= i < idx:
            idx = i
    return inner[:idx], inner[idx:]


def _new_wiki_target(target: str, ctx: LinkCtx) -> Optional[str]:
    lead = target[:len(target) - len(target.lstrip())]
    trail = target[len(target.rstrip()):]
    t = target.strip()
    has_md = t.endswith(".md")
    base = t[:-3] if has_md else t
    if not base:
        return None
    if "/" not in base:
        if base in ctx.homes:
            return f"{lead}{ctx.homes[base]}{'.md' if has_md else ''}{trail}"
        return None
    full = base if base.startswith(SPARK + "/") else f"{SPARK}/{base}"
    if ctx.skipped(full):
        return None
    cand = None
    for c in (full + ".md", full) if not has_md else (full + ".md",):
        if ctx.exists_old(c):
            cand = c
            break
    if cand is None:
        cand = full + ".md" if (has_md or full + ".md" in ctx.pm.files) else full
    new_full = ctx.pm.fwd(cand)
    if new_full == cand:
        return None
    new_base = new_full[:-3] if (cand.endswith(".md") and not has_md) else new_full
    if base.startswith(SPARK + "/"):
        out = new_base
    else:   # 不带 Spark/ 的路径：Obsidian 按路径结尾找，段数不变，取新路径的同样几段
        out = "/".join(new_base.split("/")[-len(base.split("/")):])
    if has_md and not out.endswith(".md"):
        out += ".md"
    if out == t:
        return None
    return f"{lead}{out}{trail}"


def _encode_like(orig: str, new: str) -> str:
    """按原来的写法把新路径写回（不带尖括号的）Markdown 链接：原来是 %XX 编码、全 ASCII 的，整体 quote；
    别的（直接写中文的、没编码过的）只把 %、空格、括号编码。"""
    if "%" in orig and all(ord(ch) < 128 for ch in orig):
        return urllib.parse.quote(new, safe="/")
    return new.replace("%", "%25").replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _new_md_link(url: str, src_old: str, src_new: str, ctx: LinkCtx) -> Optional[str]:
    bracket = url.startswith("<") and url.endswith(">")
    raw = url[1:-1] if bracket else url
    if not raw or raw.startswith("#") or _SCHEME.match(raw) or raw.startswith("/"):
        return None
    path, sep, anchor = raw.partition("#")
    dec = path if bracket else urllib.parse.unquote(path)
    if not dec:
        return None
    old_dir = os.path.dirname(src_old)
    new_dir = os.path.dirname(src_new)
    t_old = os.path.normpath(os.path.join(old_dir, dec)).replace(os.sep, "/")
    want = None
    if not t_old.startswith("..") and ctx.exists_old(t_old) and not ctx.skipped(t_old):
        t_new = ctx.pm.fwd(t_old)
        here = os.path.normpath(os.path.join(new_dir, dec)).replace(os.sep, "/")
        if here == t_new:
            return None   # 搬家后还对（同一个文件夹里，或者上一次已经改过）
        want = os.path.relpath(t_new, new_dir or ".").replace(os.sep, "/")
    else:
        t_root = os.path.normpath(dec).replace(os.sep, "/")
        if t_root.startswith("..") or not ctx.exists_old(t_root) or ctx.skipped(t_root):
            return None   # 本来就断了、或者指到库外：不碰
        t_new = ctx.pm.fwd(t_root)
        if t_new == t_root:
            return None
        want = t_new
    if want == dec:
        return None
    enc = want if bracket else _encode_like(path, want)
    new = enc + (sep + anchor if sep else "")
    return f"<{new}>" if bracket else new


_FENCE = re.compile(r"(?ms)^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]{0,3}\1[`~]*[ \t]*$|\Z)")
_INLINE_CODE = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)", re.S)
_MASK = "\x00{}\x00"


def _mask_code(text: str) -> tuple[str, list]:
    """Markdown 的代码块、行内代码换成占位符（里面的链接不改）。返回 (换过的全文, 原文片段)。"""
    kept: list = []

    def keep(m: re.Match) -> str:
        kept.append(m.group(0))
        return _MASK.format(len(kept) - 1)
    if "\x00" in text:
        return text, kept    # 本来就有 NUL：不冒险
    text = _FENCE.sub(keep, text)
    text = _INLINE_CODE.sub(keep, text)
    return text, kept


def _unmask(text: str, kept: list) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], text) if kept else text


def rewrite_text(text: str, src_old: str, src_new: str, ctx: LinkCtx, *, home: Optional[tuple] = None
                 ) -> tuple[str, Counter, list]:
    """一个文件的全文改写。src_old / src_new：这个文件搬家前、后的路径（相对笔记库）。返回 (新全文, 各种的处数, 样例)。"""
    c: Counter = Counter()
    samples: list = []
    ext = os.path.splitext(src_old)[1]

    def sample(kind: str, a: str, b: str) -> None:
        if len(samples) < 4:
            samples.append({"file": src_new, "kind": kind, "from": a[:160], "to": b[:160]})

    if home and ext == ".md":
        old_name, new_name = home
        lines = text.split("\n")
        for i, ln in enumerate(lines[:40]):
            if ln.strip() == f"# {old_name}":
                lines[i] = ln.replace(f"# {old_name}", f"# {new_name}", 1)
                c["home_title"] += 1
                sample("home_title", ln, lines[i])
                break
        text = "\n".join(lines)

    kept: list = []
    if ext == ".md" and "`" in text:
        text, kept = _mask_code(text)

    if "[[" in text:
        def wiki(m: re.Match) -> str:
            target, rest = _split_target(m.group(2))
            new = _new_wiki_target(target, ctx)
            if new is None:
                return m.group(0)
            kind = "wiki_home" if "/" not in target.strip() else "wiki_path"
            c[kind] += 1
            out = f"{m.group(1)}[[{new}{rest}]]"
            sample(kind, m.group(0), out)
            return out
        text = _WIKI.sub(wiki, text)

    if ext == ".md" and "](" in text:
        def md(m: re.Match) -> str:
            new = _new_md_link(m.group(2), src_old, src_new, ctx)
            if new is None:
                return m.group(0)
            c["md_link"] += 1
            out = f"{m.group(1)}({new}{m.group(3)})"
            sample("md_link", m.group(0), out)
            return out
        text = _MDLINK.sub(md, text)

    if "obsidian://" in text:
        def obs(m: re.Match) -> str:
            enc = m.group(2)
            dec = urllib.parse.unquote(enc)
            if not dec.startswith(SPARK + "/") or ctx.skipped(dec):
                return m.group(0)
            cand = dec if ctx.exists_old(dec) or not ctx.exists_old(dec + ".md") else dec + ".md"
            new = ctx.pm.fwd(cand)
            if new == cand:
                return m.group(0)
            if cand != dec:
                new = new[:-3]
            out_enc = urllib.parse.quote(new, safe=_JS_SAFE) if "%2F" in enc.upper() or "/" not in enc \
                else urllib.parse.quote(new, safe="/" + _JS_SAFE)
            c["obsidian_uri"] += 1
            sample("obsidian_uri", m.group(0), m.group(1) + out_enc)
            return m.group(1) + out_enc
        text = _OBS_URI.sub(obs, text)

    in_output = src_new.startswith(OUTPUT + "/")
    if ctx.text_pat and (in_output or ext in TEXT_PATH_EXTS) and (SPARK + "/") in text:
        def tp(m: re.Match) -> str:
            old, home_file = m.group(1), m.group(2) or ""
            c["text_path"] += 1
            full = f"{SPARK}/{old}{home_file}"
            out = ctx.pm.files[full] if home_file and full in ctx.pm.files else f"{SPARK}/{ctx.tops[old]}{home_file}"
            if len(samples) < 4:
                s = max(0, m.start() - 20)
                sample("text_path", text[s:m.end() + 30], text[s:m.start()] + out + text[m.end():m.end() + 30])
            return out
        text = ctx.text_pat.sub(tp, text)
    return _unmask(text, kept), c, samples


def scan_rewrites(vault_root: str, spark_dir: str, mv: dict, homes: list[dict], pm: PathMap,
                  chain_for: Callable[[str, str], list]) -> dict:
    """全库（不进点开头的文件夹）找要改的文件，算出改好的全文。文件现在在旧位置或者新位置（接着做时）都行。"""
    old_tops = [m["from"] for m in mv["moves"]]
    skip = {t["name"] for t in mv["trash"]}
    home_map = {h["old_name"]: h["new_name"] for h in homes}
    ctx = LinkCtx(vault_root, pm, home_map, old_tops, skip)
    home_by_new = {h["to"]: (h["old_name"], h["new_name"]) for h in homes}
    items, counts, files_by_area = [], Counter(), Counter()
    samples: list = []
    trashed = [os.path.join(spark_dir, t) for t in skip]
    for here, dirs, files in os.walk(vault_root):
        dirs[:] = [d for d in dirs if not d.startswith(".")
                   and os.path.join(here, d) not in trashed]
        for fn in files:
            if fn.startswith(".") or not fn.endswith(LINK_EXTS):
                continue
            full = os.path.join(here, fn)
            cur = os.path.relpath(full, vault_root).replace(os.sep, "/")
            data = _read_bytes(full)
            if data is None:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not any(s in text for s in ("[[", "](", "obsidian://", SPARK + "/")) and \
                    not (fn.endswith(".md") and pm.fwd(pm.rev(cur)) in home_by_new):
                continue
            old = pm.rev(cur)            # 搬家前的位置（还没搬的就是现在的位置）
            new = pm.fwd(old)
            home = home_by_new.get(new)
            out, c, smp = rewrite_text(text, old, new, ctx, home=home)
            if out == text:
                continue
            counts.update(c)
            area = new.split("/")[0]
            if area == SPARK:
                second = new.split("/")[1] if new.count("/") >= 2 else ""
                area = f"{SPARK}/{second if second in (TRACK_NEW, *inv.FIXED_KEEP) else '<节目>'}"
            files_by_area[area] += 1
            for s in smp:
                if len(samples) < 200:
                    samples.append(s)
            before = _sha(data)
            items.append({"at": cur, "to": new, "before": before, "text": out,
                          "chain": chain_for(old, before), "kinds": dict(c)})
    return {"items": items, "counts": dict(counts), "files": dict(files_by_area), "samples": samples}


def _chain_loader(vault_root: str):
    """改写前的指纹之外，手机还可能带着哪些旧指纹当基准：剪藏迁移记录 rewritten 里 after 等于它的 before，
    修改记录里 after 等于它的 content（clips.migrated_from、clips.same_content 认的那些）。"""
    from core import clips
    # 直接读文件（clips.load_journal 遇到坏文件会挪开它；出计划时一个文件都不写）
    journal = clips._journal_of(_load_json(clips.journal_path(vault_root), {}))
    raw = _load_json(clips.edits_path(vault_root), {})
    edits = {k: [e for e in v if isinstance(e, dict)] for k, v in raw.items()
             if isinstance(k, str) and isinstance(v, list)} if isinstance(raw, dict) else {}

    def chain(old_rel: str, before: str) -> list:
        out = []
        ent = journal.get("rewritten", {}).get(old_rel) or {}
        if ent.get("after") == before and isinstance(ent.get("before"), list):
            out += [b for b in ent["before"] if isinstance(b, str)]
        for e in edits.get(old_rel, []):
            if e.get("after") == before and isinstance(e.get("content"), str):
                out.append(e["content"])
        return [b for b in dict.fromkeys(out) if b != before]
    return chain


# ---------------------------------------------------------------- 计划：索引

def index_counts(spark_dir: str, spark_home: str, pm: PathMap) -> dict:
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
    staging = os.path.join(spark_home, "cable-staging", "vault")
    out["cable-staging 空文件夹"] = _empty_dirs(staging)
    return out


def _empty_dirs(root: str) -> int:
    n = 0
    if not os.path.isdir(root):
        return 0
    for here, dirs, files in os.walk(root, topdown=False):
        if os.path.normpath(here) == os.path.normpath(root):
            continue
        try:
            if not os.listdir(here):
                n += 1
        except OSError:
            pass
    return n


# ---------------------------------------------------------------- 计划（总）

def _read_pending() -> dict:
    p = paths.resolve("pending_meetings")
    data = _load_json(p, {})
    return data if isinstance(data, dict) else {}


def _show_names_path() -> str:
    return os.path.join(paths.spark_home(), "state", "show-names.json")


def build_plan(vault_root: str, *, subscriptions: Optional[list] = None, pending: Optional[dict] = None,
               snap: Optional[str] = None) -> dict:
    """只读：算出整个计划。snap：上一次没做完的 snapshot（按它的对照表接着做）。"""
    vault_root = os.path.abspath(vault_root)
    spark_dir = vault.spark_dir(vault_root)
    spark_home = paths.spark_home()
    if not os.path.isdir(spark_dir):
        raise RelayoutError(f"没有 Spark/ 文件夹：{spark_dir}")
    saved = _saved_moves(snap)
    mv = build_moves(spark_dir, saved)
    blockers, notes = list(mv["blockers"]), list(mv["notes"])
    homes, file_map, hb = _home_renames(spark_dir, mv["moves"])
    blockers += hb
    pm = PathMap(mv["prefixes"], file_map)
    renamed = {m["from"].split("/")[-1]: m["to"].split("/")[-1] for m in mv["moves"]
               if m["kind"] != "track" and m["from"].split("/")[-1] != m["to"].split("/")[-1]}
    subs = msf.read_subscriptions() if subscriptions is None else subscriptions
    pend = _read_pending() if pending is None else pending
    blockers += check_manifests(spark_dir, mv["moves"])
    blockers += check_trash(spark_dir, mv["trash"], subs, pend)
    sub_changes = subscription_changes(subs, pm, spark_dir, renamed)
    real = os.path.realpath(spark_dir)
    for it in subs:   # 指到根目录、对照表外、磁盘上有的文件夹（不是保留名）：没法知道放哪
        f = it.get("folder") or ""
        if not f:
            continue
        rel = os.path.relpath(os.path.realpath(f), real)
        if rel.startswith("..") or "/" in rel:
            continue
        if rel not in (*CONTAINERS, TRACK_NEW, *inv.FIXED_KEEP) and os.path.isdir(f) \
                and not any(c["id"] == it.get("id") for c in sub_changes):
            blockers.append(f"订阅「{it.get('name')}」指向对照表外的根目录文件夹 {rel}")
    for c in sub_changes:
        if c["folder_to"].startswith(os.path.join(spark_dir, inv.SERIES_DIR) + os.sep) \
                and not any(m["to"] == os.path.relpath(c["folder_to"], spark_dir) for m in mv["moves"]) \
                and not os.path.lexists(c["folder_to"]):
            notes.append(f"订阅「{c['name']}」的文件夹还没建（没收到过东西），只改成 {os.path.relpath(c['folder_to'], spark_dir)}")
    new_pending, pend_n, pnotes = pending_changes(pend, pm, spark_dir, renamed)
    notes += pnotes
    for rec in pend.values():
        p = rec.get("path") if isinstance(rec, dict) else None
        if isinstance(p, str):
            rel = os.path.relpath(p, real)
            if not rel.startswith("..") and "/" not in rel and os.path.isdir(p) \
                    and _abs_map(pm, real, spark_dir, p) == p and rel not in (*CONTAINERS, TRACK_NEW):
                blockers.append(f"待续跑的会议指向对照表外的根目录文件夹 {rel}")
    sn = _load_json(_show_names_path(), {})
    sn = sn if isinstance(sn, dict) else {}
    _, sn_n = show_names_changes(sn, pm, renamed)
    edits_c, renames_c = {}, {}
    from core import clips
    for folder in _clip_dirs():
        _, ec = edits_changes(_load_json(clips.edits_path(vault_root, folder), None), pm)
        _, rc = renames_changes(_load_json(clips.journal_path(vault_root, folder), None), pm)
        if ec:
            edits_c[folder] = ec
        if rc:
            renames_c[folder] = rc
    rw = scan_rewrites(vault_root, spark_dir, mv, homes, pm, _chain_loader(vault_root))
    containers = [c for c in CONTAINERS if any(m["to"].startswith(c + "/") for m in mv["moves"])
                  and not os.path.isdir(os.path.join(spark_dir, c))]
    by = Counter(m["to"].split("/")[0] for m in mv["moves"] if m["kind"] != "track")
    prior = vault_moves.load(vault_moves.moves_path())
    return {
        "vault_root": os.path.realpath(vault_root), "spark_dir": spark_dir, "spark_home": spark_home,
        "resume": snap or "",
        "moves": mv["moves"], "trash": mv["trash"], "trash_names": mv["trash_names"],
        "containers": containers, "prefixes": mv["prefixes"], "file_renames": file_map, "homes": homes,
        "summary": {"会议": by.get(inv.SUMMIT_DIR, 0), "播客": by.get(inv.SERIES_DIR, 0),
                    "改名": len(renamed) + (1 if any(m["kind"] == "track" for m in mv["moves"]) else 0),
                    "搬": sum(1 for m in mv["moves"] if m["state"] == "move"),
                    "已经搬过": sum(1 for m in mv["moves"] if m["state"] == "already"),
                    "废纸篓": sum(1 for t in mv["trash"] if t["state"] == "trash"),
                    "已经进过废纸篓": sum(1 for t in mv["trash"] if t["state"] == "gone")},
        "subscriptions": {"total": len(subs), "changes": sub_changes,
                          "names": [c for c in sub_changes if c["name_to"] != c["name"]]},
        "pending": {"total": len(pend), "changed": pend_n},
        "show_names": {"total": len(sn), "changed": sn_n},
        "edits": edits_c, "clip_journal": renames_c,
        "rewrites": rw, "indexes": index_counts(spark_dir, spark_home, pm),
        "prior_moves": {"prefixes": len(prior.get("prefixes") or {}), "rewritten": len(prior.get("rewritten") or {})},
        "blockers": blockers, "notes": notes,
    }


def signature(plan: dict) -> str:
    """锁外、锁里两次计划比这个：对照表、状态、废纸篓、订阅改动、要改写的文件和它们的指纹。"""
    sig = {"moves": [(m["from"], m["to"], m["state"]) for m in plan["moves"]],
           "trash": [(t["name"], t["state"]) for t in plan["trash"]],
           "subs": [(c["id"], c["folder_to"], c["name_to"]) for c in plan["subscriptions"]["changes"]],
           "rw": sorted((i["at"], i["before"]) for i in plan["rewrites"]["items"]),
           "homes": [(h["from"], h["state"]) for h in plan["homes"]]}
    return _sha(json.dumps(sig, ensure_ascii=False, sort_keys=True).encode("utf-8"))


# ---------------------------------------------------------------- 服务

STOP_SERVER_HINT = "先停 Spark 服务（按 8760 端口停），再重跑"


def require_server_down(fetch: Callable[[], Optional[dict]] = msf.fetch_activity, what: str = "--apply") -> str:
    """--apply、--undo 都要求服务没开：只有连不上（ConnectionRefused，fetch 返回 None）才放行；
    服务开着（不管忙不忙）、超时、HTTP 出错、回答格式不对都不动手。"""
    try:
        data = fetch()
    except Exception as e:   # noqa: BLE001
        raise RelayoutError(f"问 Spark 服务的 /api/activity 出错（{type(e).__name__}: {e}），确认不了服务停了；"
                            f"{what} 只在服务没开时做。{STOP_SERVER_HINT}") from e
    if data is not None:
        raise RelayoutError(f"Spark 服务开着；{what} 只在服务没开时做。{STOP_SERVER_HINT}")
    return "Spark 服务没开着"


# ---------------------------------------------------------------- 动手

def _raise_fd_limit() -> None:
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ImportError, ValueError, OSError):
        pass


def _lock_folders(spark_dir: str, plan: dict) -> list[str]:
    out = []
    for m in plan["moves"]:
        for rel in (m["from"], m["to"]):
            base = os.path.join(spark_dir, rel)
            out.append(base)
            if m["kind"] == "track":   # 每个订阅文件夹各有一份处理记录：旧、新位置都锁
                here = os.path.join(spark_dir, m["from"] if m["state"] == "move" else m["to"])
                for n in _top_dirs(here):
                    out.append(os.path.join(base, n))
    for t in plan["trash"]:
        out.append(os.path.join(spark_dir, t["name"]))
    seen, uniq = set(), []
    for f in out:
        k = core_manifest.lock_key(f)
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    return uniq


def new_snapshot(plan: dict) -> str:
    snap = os.path.join(snapshots_dir(), SNAP_PREFIX + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4])
    os.makedirs(os.path.join(snap, "files"), exist_ok=True)
    _write_bytes(os.path.join(snap, "plan.json"), _dumps({
        "vault_root": plan["vault_root"], "created_at": _now(),
        "moves": [{"from": m["from"], "to": m["to"], "kind": m["kind"]} for m in plan["moves"]],
        "trash_names": plan["trash_names"], "prefixes": plan["prefixes"], "file_renames": plan["file_renames"]}))
    _set_state(snap, phase="started", runs=0)
    return snap


def apply(vault_root: str, plan: dict, *, trash_dir: str = "", check_server: bool = True,
          fetch: Callable[[], Optional[dict]] = msf.fetch_activity, skip_search_index: bool = False) -> dict:
    """按计划动手（见文件头）。返回做了什么。出错抛 RelayoutError（锁里的步骤已经倒着撤回）。"""
    from core import subscriptions_store as ss, sync_lock
    vault_root = os.path.abspath(vault_root)
    spark_dir = vault.spark_dir(vault_root)
    if plan["blockers"]:
        raise RelayoutError("有不能动手的问题：" + "；".join(plan["blockers"]))
    if check_server:
        require_server_down(fetch)
    if not trash_dir:
        from core import remote_tasks
        trash_dir = remote_tasks.trash_dir()
    _raise_fd_limit()
    snap = plan.get("resume") or None
    done: dict = Counter()
    with ExitStack() as locks:
        locks.enter_context(sync_lock.hold(vault_root, "relayout"))
        for f in _lock_folders(spark_dir, plan):
            locks.enter_context(core_manifest.manifest_lock(f))
        locks.enter_context(ss._store())
        locks.enter_context(paths.state_lock("pending_meetings"))
        locks.enter_context(paths.state_lock("show-names"))
        if check_server:
            require_server_down(fetch)
        fresh = build_plan(vault_root, subscriptions=ss._load_locked(), snap=snap)
        if fresh["blockers"]:
            raise RelayoutError("拿锁以后再算一遍有不能动手的问题：" + "；".join(fresh["blockers"]))
        if signature(fresh) != signature(plan):
            raise RelayoutError("拿锁以后再算一遍，计划跟刚才不一样（这期间库或订阅变了），什么都没改；重跑一遍看新计划")
        if snap is None:
            snap = new_snapshot(fresh)
        st = _snap_state(snap)
        run = int(st.get("runs") or 0) + 1
        _set_state(snap, phase="started", runs=run)
        journal = Journal(snap, run)
        _clean_tmps(r["path"] for r in journal.records() if r.get("op") == "write" and r.get("path"))
        try:
            _apply_locked(vault_root, spark_dir, fresh, trash_dir, journal, done)
        except _Crash:
            raise
        except BaseException as e:
            failed = undo_records(snap, journal.records(run))
            if run == 1 and not failed:
                _set_state(snap, phase="rolled_back")
            if failed:
                raise RelayoutError(f"中途出错（{type(e).__name__}: {e}），撤回时有 {len(failed)} 步没撤成："
                                    + "；".join(failed) + f"；撤回记录在 {snap}") from e
            raise RelayoutError(f"中途出错（{type(e).__name__}: {e}），这一次做的已经全部撤回"
                                + ("，笔记库跟动手前一样" if run == 1 else f"；上一次做了的还在，重跑 --apply 接着做（{snap}）")) from e
        _set_state(snap, phase="locked_done")
    try:
        _finish(vault_root, spark_dir, fresh, Journal(snap, run), done, skip_search_index)
    except Exception as e:  # noqa: BLE001
        raise RelayoutError(f"搬家已经做完，收尾时出错（{type(e).__name__}: {e}）；重跑 --apply 会补做收尾（{snap}）") from e
    _set_state(snap, phase="done")
    done["snapshot"] = snap
    return dict(done)


def _trash_dest(trash_dir: str, full: str) -> str:
    """废纸篓里的目标路径（同 remote_tasks._to_trash：同名的另起「 2」「 3」，不盖掉废纸篓里已有的）。"""
    stem, ext = os.path.splitext(os.path.basename(full.rstrip(os.sep)))
    dest, n = os.path.join(trash_dir, stem + ext), 2
    while os.path.lexists(dest):
        dest, n = os.path.join(trash_dir, f"{stem} {n}{ext}"), n + 1
    return dest


def _apply_locked(vault_root: str, spark_dir: str, plan: dict, trash_dir: str,
                  journal: Journal, done: Counter) -> None:
    from core import clips, subscriptions_store as ss
    pm = PathMap(plan["prefixes"], plan["file_renames"])
    renamed = {m["from"].split("/")[-1]: m["to"].split("/")[-1] for m in plan["moves"]
               if m["kind"] != "track" and m["from"].split("/")[-1] != m["to"].split("/")[-1]}
    # 1. 废纸篓
    for t in plan["trash"]:
        if t["state"] != "trash":
            continue
        full = os.path.join(spark_dir, t["name"])
        os.makedirs(trash_dir, exist_ok=True)
        dest = _trash_dest(trash_dir, full)
        journal.add({"op": "trash", "src": full, "dst": dest})   # 先记目标路径，再挪：中途被杀也找得回来
        shutil.move(full, dest)
        _fsync_dir(spark_dir)
        done["trashed"] += 1
    _checkpoint("trash")
    # 2. 搬文件夹
    for c in plan["containers"]:
        p = os.path.join(spark_dir, c)
        if not os.path.isdir(p):
            journal.add({"op": "mkdir", "path": p})
            os.mkdir(p)
    for m in plan["moves"]:
        if m["state"] != "move":
            if m["state"] == "already":
                done["already_moved"] += 1
            continue
        src, dst = os.path.join(spark_dir, m["from"]), os.path.join(spark_dir, m["to"])
        if os.path.lexists(dst):
            raise RelayoutError(f"撞名：{m['to']}")
        parent = os.path.dirname(dst)
        if not os.path.isdir(parent):
            journal.add({"op": "mkdir", "path": parent})
            os.mkdir(parent)
        journal.add({"op": "rename", "src": src, "dst": dst})
        os.rename(src, dst)
        done["moved"] += 1
        _checkpoint("move")
    _checkpoint("moves")
    # 3. 主页改名
    for h in plan["homes"]:
        if h["state"] != "rename":
            continue
        src, dst = os.path.join(vault_root, h["from"]), os.path.join(vault_root, h["to"])
        src = os.path.join(os.path.dirname(dst), os.path.basename(src))   # 文件夹已经搬过去了
        if os.path.lexists(dst):
            raise RelayoutError(f"撞名：{h['to']}")
        journal.add({"op": "rename", "src": src, "dst": dst})
        os.rename(src, dst)
        done["homes_renamed"] += 1
    _checkpoint("homes")
    # 4. 改链接
    for it in plan["rewrites"]["items"]:
        path = os.path.join(vault_root, *it["to"].split("/"))
        cur = _read_bytes(path)
        if cur is None or _sha(cur) != it["before"]:
            raise RelayoutError(f"{it['to']} 在算计划以后变了，不改它")
        journal.write(path, it["text"].encode("utf-8"), kind="content", vrel=it["to"], chain=tuple(it["chain"]))
        done["rewritten_files"] += 1
    _checkpoint("rewrite")
    # 5. 订阅（已经拿着订阅列表锁）
    sub_path = ss._CURRENT[-1]
    items = ss._load_locked()
    changes = {c["id"]: c for c in subscription_changes(items, pm, spark_dir, renamed)}
    if changes:
        for item in items:
            c = changes.get(item.get("id"))
            if not c:
                continue
            item["folder"] = c["folder_to"]
            if c["output_dir_to"] != c["output_dir"]:
                item["output_dir"] = c["output_dir_to"]
            if c["name_to"] != c["name"]:
                item["name"] = c["name_to"]
        journal.write(sub_path, json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8"), kind="state")
        done["subscriptions"] = len(changes)
        done["subscription_names"] = sum(1 for c in changes.values() if c["name_to"] != c["name"])
    _checkpoint("subscriptions")
    # 6. 待续跑会议
    ppath = paths.resolve("pending_meetings")
    pend = _load_json(ppath, {})
    if isinstance(pend, dict) and pend:
        new_pend, n, _ = pending_changes(pend, pm, spark_dir, renamed)
        if n:
            journal.write(ppath, json.dumps(new_pend, ensure_ascii=False, indent=2).encode("utf-8"), kind="state")
            done["pending_meetings"] = n
    _checkpoint("pending")
    # 7. 取名对照表
    snp = _show_names_path()
    sn = _load_json(snp, {})
    if isinstance(sn, dict) and sn:
        new_sn, n = show_names_changes(sn, pm, renamed)
        if n:
            journal.write(snp, _dumps(new_sn), kind="state")
            done["show_names"] = n
    _checkpoint("show_names")
    # 8. 剪藏、论文的修改记录和迁移记录
    for folder in _clip_dirs():
        if not os.path.isdir(os.path.join(vault_root, *folder.split("/"))):
            continue   # 没有这个文件夹：不为拿锁建出它来
        with clips.journal_lock(vault_root, folder):
            ep = clips.edits_path(vault_root, folder)
            new, c = edits_changes(_load_json(ep, None), pm)
            if new is not None:
                journal.write(ep, json.dumps(new, ensure_ascii=False).encode("utf-8"), kind="state")
                done["edits_keys"] += c.get("keys", 0)
            jp = clips.journal_path(vault_root, folder)
            new, c = renames_changes(_load_json(jp, None), pm)
            if new is not None:
                journal.write(jp, _dumps(new), kind="state")
                done["clip_journal"] += sum(c.values())
    _checkpoint("clips")
    # 9. 别名表
    table = moves_table(plan, journal)
    data = _dumps(table)
    os.makedirs(os.path.dirname(vault_moves.moves_path()), exist_ok=True)
    journal.write(vault_moves.moves_path(), data, kind="state")
    journal.write(os.path.join(vault_root, *vault_moves.MIRROR_REL.split("/")), data, kind="state")
    done["moves_prefixes"] = len(table["prefixes"])
    done["moves_rewritten"] = len(table["rewritten"])
    _checkpoint("moves_table")


def moves_table(plan: dict, journal: Journal) -> dict:
    """别名表：原来的表（如果有）加上这次的 prefixes、trashed、rewritten（这个 snapshot 每一次改过内容的文件）。"""
    table = vault_moves.load(vault_moves.moves_path())
    table = json.loads(json.dumps(table))
    table.setdefault("prefixes", {}).update(plan["prefixes"])
    trashed = set(table.get("trashed") or [])
    trashed.update(f"{SPARK}/{t}/" for t in plan["trash_names"])
    table["trashed"] = sorted(trashed)
    rw = table.setdefault("rewritten", {})
    for r in journal.records():
        if r.get("op") == "write" and r.get("kind") == "content" and r.get("vrel") and r.get("before"):
            prev = rw.get(r["vrel"])
            before = [r["before"], *r.get("chain", [])]
            if prev and prev.get("after") == r["before"]:
                before = list(prev.get("before") or []) + before   # 同一个文件改过两次：两次的改前都认
            rw[r["vrel"]] = {"before": [b for b in dict.fromkeys(before) if b != r["after"]], "after": r["after"]}
    table["version"] = vault_moves.VERSION
    table["moved_at"] = table.get("moved_at") or _now()
    return vault_moves.normalize(table)


def _finish(vault_root: str, spark_dir: str, plan: dict, journal: Journal, done: Counter,
            skip_search_index: bool) -> None:
    from core import related_store, tags
    pm = PathMap(plan["prefixes"], plan["file_renames"])
    # 标签
    tp = tags.path(vault_root)
    with tags._WRITE_LOCK:
        data, state = tags._read(tp)
        if state == "":
            n = 0
            for sect in ("docs", "sources"):
                d = data.get(sect) or {}
                new: dict = {}
                for k, v in d.items():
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
        else:
            done["tags_skipped"] = state
    # 相关推荐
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
    # 全文索引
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
    # 数据线暂存的空文件夹
    staging = os.path.join(paths.spark_home(), "cable-staging", "vault")
    if os.path.isdir(staging):
        before = _empty_dirs(staging)
        from core import cable_sync
        cable_sync._prune_empty_dirs(staging)
        done["staging_empty_removed"] = before - _empty_dirs(staging)


# ---------------------------------------------------------------- 撤回（--undo）

def resolve_snapshot(arg: str) -> str:
    """--undo 的参数：snapshot 文件夹的路径，或者只写文件夹名（在 SPARK_HOME/migrate-snapshots/ 下找）。"""
    for cand in (os.path.expanduser(arg), os.path.join(snapshots_dir(), arg)):
        if cand and os.path.isfile(os.path.join(cand, "journal.jsonl")):
            return os.path.abspath(cand)
    try:
        have = sorted(n for n in os.listdir(snapshots_dir()) if n.startswith(SNAP_PREFIX))
    except OSError:
        have = []
    raise RelayoutError(f"找不到 snapshot「{arg}」。--undo 要传 {snapshots_dir()} 下 {SNAP_PREFIX}<时间> 文件夹的路径"
                        f"或名字（里面要有 journal.jsonl）；现有的：{'、'.join(have) or '没有'}")


def undo_snapshot(snap: str, *, check_server: bool = True,
                  fetch: Callable[[], Optional[dict]] = msf.fetch_activity) -> list[str]:
    """按 journal 倒着撤回全部。搬家以后又被改过的文件（内容不是搬家写进去的那版）不动，列进返回的清单。"""
    from core import clips, subscriptions_store as ss
    snap = resolve_snapshot(snap)
    if check_server:
        require_server_down(fetch, "--undo")
    recs = Journal(snap, 0).records()
    if not recs:
        raise RelayoutError(f"{snap} 里没有撤回记录")
    vault_root = (_load_json(os.path.join(snap, "plan.json"), {}) or {}).get("vault_root") or ""
    with ExitStack() as locks:
        locks.enter_context(ss._store())
        locks.enter_context(paths.state_lock("pending_meetings"))
        locks.enter_context(paths.state_lock("show-names"))
        for folder in _clip_dirs() if vault_root else ():
            if os.path.isdir(os.path.join(vault_root, *folder.split("/"))):
                locks.enter_context(clips.journal_lock(vault_root, folder))
        failed = undo_records(snap, recs)
    _set_state(snap, phase="undone" if not failed else "undo_partial")
    return failed


# ---------------------------------------------------------------- 核对

def verify(vault_root: str) -> dict:
    """docs §6 的自动部分：再算一遍对照表、看 Spark/ 下剩什么、按旧前缀记着的索引还剩几条。"""
    spark_dir = vault.spark_dir(vault_root)
    base = inv.build_map(spark_dir)
    tops = _top_dirs(spark_dir)
    allowed = {*CONTAINERS, TRACK_NEW, *inv.FIXED_KEEP}
    table = vault_moves.load(vault_moves.moves_path())
    olds = tuple(table.get("prefixes") or {})
    left = Counter()
    tags = _load_json(os.path.join(spark_dir, ".tags.json"), {})
    for sect in ("docs", "sources"):
        for k in (tags.get(sect) or {}) if isinstance(tags, dict) else {}:
            if (f"{SPARK}/{k}/").startswith(olds) or f"{SPARK}/{k}".startswith(olds):
                left[f".tags.json {sect}"] += 1
    rel = _load_json(os.path.join(spark_dir, ".related.json"), {})
    for k in ((rel.get("docs") or {}) if isinstance(rel, dict) else {}):
        if f"{SPARK}/{k}".startswith(olds):
            left[".related.json"] += 1
    subs = msf.read_subscriptions()
    for s in subs:
        r = os.path.relpath(os.path.realpath(s.get("folder") or "/"), os.path.realpath(spark_dir))
        if (f"{SPARK}/{r}/").startswith(olds):
            left["订阅"] += 1
    return {"moves_left": len(base["moves"]), "trash_left": len(base["trash"]), "problems": base["problems"],
            "spark_top": tops, "unexpected_top": [t for t in tops if t not in allowed],
            "会议": len(_top_dirs(os.path.join(spark_dir, inv.SUMMIT_DIR))),
            "播客": len(_top_dirs(os.path.join(spark_dir, inv.SERIES_DIR))),
            "信息": len(_top_dirs(os.path.join(spark_dir, TRACK_NEW))),
            "old_prefix_left": dict(left), "moves_table": {"prefixes": len(table["prefixes"]),
                                                           "trashed": table["trashed"],
                                                           "rewritten": len(table["rewritten"])}}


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
    lines += ["| 步骤 | 数量 |", "|---|---|",
              f"| 进 会议/ | {s['会议']} |", f"| 进 播客/ | {s['播客']} |",
              f"| 改名（含 信息跟进 → 信息） | {s['改名']} |",
              f"| 要搬的文件夹 / 已经搬过 | {s['搬']} / {s['已经搬过']} |",
              f"| 进废纸篓 / 已经进过 | {s['废纸篓']} / {s['已经进过废纸篓']} |",
              f"| 要建的容器 | {'、'.join(plan['containers']) or '无'} |",
              f"| 主页改名 | {sum(1 for h in plan['homes'] if h['state'] == 'rename')} |",
              f"| 订阅改 folder / 改 name（共 {plan['subscriptions']['total']} 条） | "
              f"{len(plan['subscriptions']['changes'])} / {len(plan['subscriptions']['names'])} |",
              f"| 待续跑会议（共 {plan['pending']['total']} 条） | {plan['pending']['changed']} |",
              f"| 取名对照表（共 {plan['show_names']['total']} 条） | {plan['show_names']['changed']} |",
              f"| 改链接的文件 | {len(plan['rewrites']['items'])} |"]
    for k, v in sorted(plan["rewrites"]["counts"].items()):
        lines.append(f"| 　链接：{k} | {v} |")
    for k, v in sorted(plan["rewrites"]["files"].items()):
        lines.append(f"| 　文件在：{k} | {v} |")
    for folder, c in plan["edits"].items():
        lines.append(f"| {folder}/.edits.json 改键 / 墓碑 / 图片 | {c.get('keys', 0)} / {c.get('tombstones', 0)} / {c.get('images', 0)} |")
    for folder, c in plan["clip_journal"].items():
        lines.append(f"| {folder}/.renames.json renames / rewritten / images | "
                     f"{c.get('renames', 0)} / {c.get('rewritten', 0)} / {c.get('images', 0)} |")
    for k, v in plan["indexes"].items():
        lines.append(f"| {k} | {v if not isinstance(v, list) else ' / '.join(map(str, v))} |")
    lines.append(f"| 别名表 prefixes（原来的表 {plan['prior_moves']['prefixes']} 条） | {len(plan['prefixes'])} |")
    lines += ["", "新旧路径（相对 Spark/）："]
    for m in plan["moves"]:
        lines.append(f"  [{m['state']}] {m['from']} → {m['to']}")
    for t in plan["trash"]:
        lines.append(f"  [{t['state']}] {t['name']} → 废纸篓")
    for h in plan["homes"]:
        lines.append(f"  主页 [{h['state']}] {h['from']} → {h['to']}")
    if plan["subscriptions"]["names"]:
        lines.append("订阅改名：" + "、".join(f"{c['name']} → {c['name_to']}" for c in plan["subscriptions"]["names"]))
    smp = plan["rewrites"]["samples"]
    if smp:
        lines += ["", "链接改写样例："]
        by_kind: dict = {}
        for x in smp:
            by_kind.setdefault(x["kind"], []).append(x)
        for kind, xs in by_kind.items():
            for x in xs[:3]:
                lines.append(f"  [{kind}] {x['file']}：{x['from']!r} → {x['to']!r}")
    for n in plan["notes"]:
        lines.append(f"注意：{n}")
    lines.append(f"不能动手的问题：{len(plan['blockers'])} 个")
    for b in plan["blockers"]:
        lines.append(f"不能动手：{b}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="笔记库分层搬家（默认只出计划）")
    ap.add_argument("--vault", default="", help="笔记库根目录（默认同 Spark 设置）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-server-check", action="store_true", help="试跑临时副本用：不问 Spark 服务")
    ap.add_argument("--trash-dir", default="", help="试跑用：要进废纸篓的文件夹挪到这里")
    ap.add_argument("--skip-search-index", action="store_true")
    ap.add_argument("--undo", default="", help="按这个 snapshot 的撤回记录倒着撤回（服务没开时）")
    args = ap.parse_args(argv)
    root = os.path.abspath(os.path.expanduser(args.vault or vault.vault_root()))
    if args.undo:
        try:
            failed = undo_snapshot(args.undo, check_server=not args.no_server_check)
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
    snap = find_resumable(root)
    try:
        plan = build_plan(root, snap=snap)
    except (RelayoutError, core_manifest.ManifestCorrupt) as e:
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
                     trash_dir=args.trash_dir)
    except RelayoutError as e:
        print(f"没做完：{e}", file=sys.stderr)
        return 1
    print(json.dumps(done, ensure_ascii=False, indent=1))
    print(json.dumps(verify(root), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
