"""个人版连接公共服务器（M8，docs/云端规格/v0.8-个人版连接.md）。

没填公共服务器地址和邮箱 = 这个模块什么都不做：不起线程、不发请求、不建文件、不写日志、不碰钥匙串。

下行（每 30 分钟一轮，也可手动）：GET /follows/tree，对每个文件比本地 blob sha，不同或没有的 GET /public/file 下载。
- 状态文件 <设置文件旁边>/public-link.json（不在笔记库里）：每个公共文件下载时的 sha、上行已传的划线指纹、待确认的同一节目、上次结果。
  令牌只在内存里，不落盘；密码只在钥匙串（core/public_keychain）。
- 本地被改过 = 本地 sha != 记录的 sha。被改过的覆盖前先移进废纸篓。没改过的直接覆盖。
- 文件里有划线、批注、读后感（annotations.has_notes）：不覆盖正文，新版本存成同目录「文件名.云端新版.md」（已有就覆盖那个副本）。
- 图片等非 .md 文件：只增不覆盖。服务器上没有了的文件：本地不删，只去掉记录。
- 本地有文件、状态里没有记录、内容又不一样（不是这个功能写的，或断开重连过）：不碰，记一笔「冲突」。
- 下载先落到 <设置文件旁边>/public-link-tmp/，核对 blob sha 一致才放进笔记库（同目录临时文件 + os.replace），
  放进去这一步在笔记库同步锁（core/sync_lock）里；网络传输在锁外。
- 路径必须是 Spark/ 下的规范路径，不许 ..、绝对路径、反斜杠、点开头的段、符号链接；单文件 20 MB、一轮 200 MB、累计 5 GB 上限。

上行：对本地有划线的公共文章，PUT /public-notes/highlights，只传自上次以来变过的（指纹含划线集合和云端正文 sha）。
全部 skipped 时不再重复传同一份；刚另存「云端新版」的文章同样先不传。「计入」开关关了就不传，并 PUT /account/social false。
订阅建议、公开批注/读后感、广场剪藏三步：只有 core/public_client.PublicClient 里的封装，没有界面。
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from core import annotations, atomic, sync_lock, vault, vault_media
from core import settings as core_settings
from core import public_client
from core import public_highlights as hl
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError as SandboxError
from core.public_client import (AccountClosing, ApiError, ClientError, LoginFailed, NetworkError, PublicClient,
                                TooLarge, backoff_seconds)
from core.public_keychain import Keychain, KeychainError, valid_password

log = logging.getLogger("spark.public_link")

INTERVAL = 30 * 60                       # 一轮的间隔（秒）
FIRST_DELAY = 20                         # 服务启动后等这么久再跑第一轮
MAX_FILE_BYTES = 20 * 1024 * 1024        # 单文件：跟服务器广场剪藏单张图片上限（20 MB）一样；.md 正文服务器侧最大 4 MB
MAX_ROUND_BYTES = 200 * 1024 * 1024      # 一轮：约 10 个最大文件；家用上行下行都不会拖一个钟头。没下完的下一轮接着下
MAX_TOTAL_BYTES = 5 * 1024 * 1024 * 1024  # 累计：笔记库里公共文件加起来的上限（Spark/ 整个同步到手机，再大手机装不下）
MAX_TREE_FILES = 20000                   # 服务器响应本来就最多这么多
PAUSE_BETWEEN_FILES = 0.05               # 逐个下载，每个之后停一下，不一口气压服务器
PAUSE_BETWEEN_UPLOADS = 1.5              # 服务器每分钟 60 次写；这里最多约 40 次
MAX_UPLOADS_PER_ROUND = 100
NEWER_SUFFIX = ".云端新版.md"
SYNC_OWNER = "public_link"

KEYCHAIN: Optional[Keychain] = None      # 测试注入内存假实现
TRANSPORT: Optional[Callable] = None     # 测试注入
SLEEP: Callable[[float], None] = time.sleep


class Stopped(RuntimeError):
    """断开了或设置清空了：这一轮收手，不再写状态。"""


class PathRejected(ValueError):
    pass


# ---------------------------------------------------------------- 配置和位置

@dataclass(frozen=True)
class Config:
    url: str
    email: str
    count: bool

    @property
    def account(self) -> str:
        return f"{self.email}@{urllib.parse.urlsplit(self.url).netloc}"


def config() -> Optional[Config]:
    """设置里填了地址和邮箱才算连着。只读设置，不碰别的。"""
    s = core_settings.load().get("public_server") or {}
    url, email = s.get("url") or "", s.get("email") or ""
    if not url or not email:
        return None
    return Config(url, email, s.get("count_highlights") is not False)


def _home() -> str:
    return os.path.dirname(core_settings.settings_path())


def state_path() -> str:
    return os.path.join(_home(), "public-link.json")


def staging_dir() -> str:
    return os.path.join(_home(), "public-link-tmp")


def _keychain() -> Keychain:
    global KEYCHAIN
    if KEYCHAIN is None:
        KEYCHAIN = Keychain()
    return KEYCHAIN


# ---------------------------------------------------------------- 状态文件

_STATE_LOCK = threading.RLock()
_RT = {"gen": 0, "thread": None, "client": None, "client_key": None, "running": False, "manual": False,
       "fails": 0, "phase": "", "active": None}
_RUN_LOCK = threading.Lock()


def _stop_requested() -> bool:
    """给下载循环用：这一轮的设置被断开或换掉了，就别再读了。"""
    a = _RT.get("active")
    return a is not None and (a != _RT["gen"] or config() is None)


public_client.STOP_CHECK = _stop_requested
_WAKE = threading.Event()


def _fresh_state(cfg: Optional[Config]) -> dict:
    return {"version": 1, "server": cfg.url if cfg else "", "email": cfg.email if cfg else "", "files": {}, "hl": {},
            "social": None, "merge": {}, "paused": [], "shared": {}, "clips": {}, "halt": "", "last": {}, "notes": []}


def load_state(cfg: Optional[Config] = None) -> dict:
    import json
    with _STATE_LOCK:
        try:
            with open(state_path(), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return _fresh_state(cfg)
    if not isinstance(data, dict) or data.get("version") != 1:
        return _fresh_state(cfg)
    base = _fresh_state(cfg)
    base.update({k: v for k, v in data.items() if k in base})
    if cfg and (base["server"], base["email"]) != (cfg.url, cfg.email):
        # 换了服务器或账号：旧记录对不上，丢掉（已下载的文件不动）
        return _fresh_state(cfg)
    return base


def _save_state(st: dict, gen: int) -> None:
    with _STATE_LOCK:
        if gen != _RT["gen"]:
            return                                          # 已经断开：别把状态文件写回来
        os.makedirs(_home(), exist_ok=True)
        atomic.write_json(state_path(), st, indent=1)


# ---------------------------------------------------------------- 路径

def safe_target(vault_real: str, rel: str) -> str:
    """云端给的相对路径 → 笔记库里的绝对路径。必须在 Spark/ 下；已有的每一级都不能是符号链接。不合规抛 PathRejected。"""
    try:
        parts = sandbox.check_relative(rel)
    except SandboxError as e:
        raise PathRejected(e.message) from None
    if parts[0] != vault.SPARK_DIRNAME or len(parts) < 2:
        raise PathRejected("路径不在 Spark/ 下")
    if any(len(p.encode("utf-8")) > 250 for p in parts):
        raise PathRejected("文件名太长")
    cur = vault_real
    for i, p in enumerate(parts):
        cur = os.path.join(cur, p)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as e:
            raise PathRejected(f"读不了路径：{type(e).__name__}") from None
        if stat.S_ISLNK(st.st_mode):
            raise PathRejected("路径里有符号链接")
        last = i == len(parts) - 1
        if last and not stat.S_ISREG(st.st_mode):
            raise PathRejected("目标不是普通文件")
        if not last and not stat.S_ISDIR(st.st_mode):
            raise PathRejected("路径中间有一段不是文件夹")
    return os.path.join(vault_real, *parts)


def newer_name(rel: str) -> str:
    return rel[:-3] + NEWER_SUFFIX if rel.lower().endswith(".md") else rel + NEWER_SUFFIX


# ---------------------------------------------------------------- 废纸篓、通知

def _trash(full: str) -> str:
    from core import remote_tasks
    return remote_tasks._to_trash(full, kind="edit")


def _notify(kinds) -> None:
    try:
        from core import vault_events
        vault_events.notify_kinds(SYNC_OWNER, kinds)
    except Exception:   # noqa: BLE001  通知没发出去不影响同步
        pass


def _read_text(full: str) -> str:
    with open(full, "rb") as f:
        return f.read().decode("utf-8", errors="replace")


# ---------------------------------------------------------------- 一轮

class _Round:
    def __init__(self, cfg: Config, client: PublicClient, st: dict, gen: int):
        self.cfg, self.client, self.st, self.gen = cfg, client, st, gen
        self.vault_real = os.path.realpath(vault.vault_root())
        self.bytes = 0
        self.count = {"new": 0, "updated": 0, "trashed": 0, "newer": 0, "same": 0, "kept": 0, "conflict": 0,
                      "adopted": 0, "waiting": 0, "errors": 0, "uploaded": 0, "partial": False}
        self.errors: list[str] = []
        self._dir_shas: dict[str, dict] = {}

    def alive(self) -> None:
        if _RT["gen"] != self.gen or config() is None:
            raise Stopped()

    def err(self, path: str, why: str) -> None:
        self.count["errors"] += 1
        if len(self.errors) < 20:
            self.errors.append(f"{path}：{why}")
        log.warning("公共服务器同步：%s：%s", path, why)

    # ---- 下行
    def down(self, tree: dict) -> dict[str, dict]:
        """返回 {云端路径: 清单项}（给上行用）。"""
        st = self.st
        notes: list[str] = []
        subs = tree.get("subscriptions") if isinstance(tree, dict) else None
        if not isinstance(subs, list):
            raise NetworkError("清单格式不对")
        if any(isinstance(s, dict) and s.get("truncated") for s in subs):
            notes.append("服务器清单被截断（某个订阅超过 5000 个文件），多出的没有同步")
        plan: list[tuple[dict, str, bool]] = []       # (清单项, 本地相对路径, 是否并进个人版订阅)
        seen: set[str] = set()
        self._detect_merges(subs)
        for sub in subs:
            if not isinstance(sub, dict) or not isinstance(sub.get("files"), list):
                continue
            entry = st["merge"].get(sub.get("id"))
            status = entry.get("status") if entry else ""
            if status == "pending":
                self.count["waiting"] += len(sub["files"])
                continue
            for f in sub["files"]:
                if not isinstance(f, dict) or not isinstance(f.get("path"), str) or f["path"] in seen:
                    continue
                if len(seen) >= MAX_TREE_FILES:
                    notes.append(f"清单超过 {MAX_TREE_FILES} 个文件，多出的没有同步")
                    break
                seen.add(f["path"])
                dest, merged = f["path"], False
                if status == "accepted" and entry.get("personal_folder") and entry.get("public_folder"):
                    pf = entry["public_folder"].rstrip("/") + "/"
                    if f["path"].startswith(pf):
                        dest = entry["personal_folder"].rstrip("/") + "/" + f["path"][len(pf):]
                        merged = True
                plan.append((f, dest, merged))
        by_path = {f["path"]: f for f, _d, _m in plan}
        truncated = any(isinstance(s, dict) and s.get("truncated") for s in subs) or len(seen) >= MAX_TREE_FILES
        if not truncated and not self.count["waiting"]:
            for gone in [p for p in st["files"] if p not in by_path]:
                del st["files"][gone]                       # 服务器上没有了：只去掉记录，本地不删
                st["hl"].pop(gone, None)
        st["notes"] = notes
        for f, dest, merged in plan:
            self.alive()
            if self.bytes >= MAX_ROUND_BYTES:
                self.count["partial"] = True
                break
            try:
                self._one(f, dest, merged)
            except PathRejected as e:
                self.err(str(f.get("path"))[:200], f"路径被拒绝：{e}")
            SLEEP(PAUSE_BETWEEN_FILES)
        return by_path

    def _one(self, f: dict, dest: str, merged: bool) -> int:
        st = self.st
        path, sha, size = f["path"], f.get("sha"), f.get("size")
        if not (isinstance(sha, str) and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
                and isinstance(size, int) and size >= 0):
            self.err(path, "清单项不合规")
            return 0
        full = safe_target(self.vault_real, dest)
        if size > MAX_FILE_BYTES:
            self.err(path, f"文件太大（{size} 字节，上限 {MAX_FILE_BYTES}）")
            return 0
        rec = st["files"].get(path)
        is_md = path.lower().endswith(".md")
        act = self._decide(full, rec, sha, is_md)
        target = full
        if act == "newer":
            target = safe_target(self.vault_real, newer_name(dest))
            if os.path.lexists(target) and self._sha(target) == sha:
                if not (rec and rec.get("newer_sha") == sha):
                    self._after(path, dest, sha, size, rec, act, merged)
                return 0                                    # 这个云端新版已经存过了
        if act == "write" and merged:
            twin = self._same_sha_in(os.path.dirname(full), sha)
            if twin:
                st["files"][path] = {"sha": sha, "size": size, "dest": dest, "adopted": True}
                self.count["adopted"] += 1
                return 0
        if act in ("same", "unchanged", "keep_binary", "conflict"):
            self._after(path, dest, sha, size, rec, act, merged)
            return 0
        if sum(int(r.get("size") or 0) for r in st["files"].values()) + size > MAX_TOTAL_BYTES:
            self.err(path, "公共文件累计已达 5 GB 上限，不再下载新文件")
            return 0
        staged = self._fetch(path, sha, size)
        if staged is None:
            return 0
        try:
            self.bytes += size                              # _fetch 已核对：实际字节数等于清单 size
            with sync_lock.hold(self.vault_real, SYNC_OWNER):
                self.alive()
                full = safe_target(self.vault_real, dest)
                act2 = self._decide(full, rec, sha, is_md)  # 下载期间文件可能变了：在锁里再判断一次
                target = safe_target(self.vault_real, newer_name(dest)) if act2 == "newer" else full
                if act2 in ("same", "unchanged", "keep_binary", "conflict"):
                    self._after(path, dest, sha, size, rec, act2, merged)
                    return size
                if act2 == "write" and os.path.lexists(target):
                    raise PathRejected("目标刚被占用")
                # 云端新版副本已存在（用户可能改过）：先进废纸篓再覆盖
                trash = act2 == "trash_overwrite" or (act2 == "newer" and os.path.lexists(target))
                self._place(staged, target, trash=trash)
            self._after(path, dest, sha, size, rec, act2, merged)
            _notify(["new" if act2 == "write" else "edit"])
            return size
        finally:
            _rm(staged)

    @staticmethod
    def _sha(p: str) -> str:
        return vault_media.blob_sha_file(p)

    def _decide(self, full: str, rec: Optional[dict], sha: str, is_md: bool) -> str:
        if not os.path.lexists(full):
            return "write"
        lsha = self._sha(full)
        if lsha == sha:
            return "same"
        if rec and rec.get("sha") == sha:
            return "unchanged"                              # 云端自上次下载后没变；本地怎么改的都与云端无关
        if not is_md:
            return "keep_binary"                            # 图片等：只增不覆盖
        if rec is None:
            return "conflict"                               # 没有记录：不是这个功能写的，不碰
        if annotations.has_notes(_read_text(full)):
            return "newer"                                  # 有划线、批注、读后感：不覆盖正文
        if not rec.get("sha"):
            return "conflict"
        if lsha == rec["sha"]:
            return "overwrite"
        return "trash_overwrite"                            # 本地被改过：旧文件先进废纸篓

    def _after(self, path, dest, sha, size, rec, act, merged) -> None:
        """记一笔状态和计数。"""
        st = self.st
        c = self.count
        if act == "unchanged":
            c["same"] += 1
            return
        if act == "same":
            c["same"] += 1
            r = {"sha": sha, "size": size}
            if dest != path:
                r["dest"] = dest
            st["files"][path] = r
            return
        if act == "keep_binary":
            c["kept"] += 1
            return
        if act == "conflict":
            c["conflict"] += 1
            return
        r = dict(rec or {})
        if act == "newer":
            c["newer"] += 1
            r.setdefault("sha", "")
            r.update(newer=True, newer_sha=sha, hl_guarded=False)
            if dest != path:
                r["dest"] = dest
            st["files"][path] = r
            return
        c["new" if act == "write" else "updated"] += 1
        if act == "trash_overwrite":
            c["trashed"] += 1
        r = {"sha": sha, "size": size}
        if dest != path:
            r["dest"] = dest
        st["files"][path] = r

    def _fetch(self, path: str, sha: str, size: int) -> Optional[str]:
        os.makedirs(staging_dir(), exist_ok=True)
        staged = os.path.join(staging_dir(), uuid.uuid4().hex)
        try:
            n = self.client.download(path, staged, min(MAX_FILE_BYTES, size + 1))
            if n != size or os.path.getsize(staged) != size:
                self.err(path, f"实际字节数和清单不符（清单 {size}，实际 {n}），没有替换")
                _rm(staged)
                return None
            if self._sha(staged) != sha:
                self.err(path, "下载内容和清单里的 sha 对不上，没有替换，下一轮重试")
                _rm(staged)
                return None
            return staged
        except TooLarge:
            self.err(path, "实际大小超过清单里的 size，没有替换")
        except ApiError as e:
            if e.status == 429 or e.status >= 500:
                _rm(staged)
                raise
            self.err(path, f"服务器回 {e.status} {e.code}")
        except OSError as e:
            self.err(path, f"写临时文件失败：{type(e).__name__}")
        except BaseException:
            _rm(staged)                                     # 网络错误、登录失败、账号注销、停止：先删临时文件再抛
            raise
        _rm(staged)
        return None

    def _place(self, staged: str, target: str, trash: bool) -> None:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        safe_target(self.vault_real, os.path.relpath(target, self.vault_real).replace(os.sep, "/"))   # 建完文件夹再查一遍
        tmp = f"{target}.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copyfile(staged, tmp)
            trashed = ""
            if trash:
                trashed = _trash(target)
            try:
                os.replace(tmp, target)
            except OSError:
                if trashed:
                    try:
                        shutil.move(trashed, target)       # 放不进去：把旧文件从废纸篓放回去
                    except OSError:
                        pass
                raise
        finally:
            _rm(tmp)
        if target.endswith(".md"):
            atomic._note_search_index(target)

    def _same_sha_in(self, folder: str, sha: str) -> str:
        """个人版订阅文件夹里有没有内容一样（sha 相同）的文件。每个文件夹每轮只扫一遍。"""
        table = self._dir_shas.get(folder)
        if table is None:
            table = {}
            try:
                for name in os.listdir(folder):
                    p = os.path.join(folder, name)
                    if os.path.isfile(p) and not os.path.islink(p) and os.path.getsize(p) <= MAX_FILE_BYTES:
                        table.setdefault(self._sha(p), name)
            except OSError:
                pass
            self._dir_shas[folder] = table
        return table.get(sha, "")

    # ---- 同一节目
    def _detect_merges(self, subs: list) -> None:
        followed = [s for s in subs if isinstance(s, dict) and s.get("kind") in ("podcast", "track")
                    and isinstance(s.get("id"), str)]
        if not followed:
            return
        personal = _personal_subs()
        if not personal:
            return
        from core import clips
        mine: dict[str, dict] = {}
        for p in personal:
            ident = clips.link_identity(p["url"])
            if ident:
                mine.setdefault(ident, p)
        if not mine:
            return
        todo = [s for s in followed if s["id"] not in self.st["merge"]]
        if not todo:
            return
        pubs = {x.get("id"): x for x in self.client.public_subscriptions()}
        for s in todo:
            pub = pubs.get(s["id"]) or {}
            url = pub.get("url")
            hit = mine.get(clips.link_identity(url)) if isinstance(url, str) and url else None
            if hit is None:
                continue
            folder = ""
            try:
                real = os.path.realpath(hit.get("folder") or "")
                rel = os.path.relpath(real, self.vault_real).replace(os.sep, "/")
                if rel.startswith(vault.SPARK_DIRNAME + "/") and ".." not in rel.split("/"):
                    folder = rel
            except (ValueError, OSError):
                pass
            self.st["merge"][s["id"]] = {"status": "pending", "name": str(s.get("name") or "")[:100],
                                         "personal_id": hit.get("id"), "personal_name": str(hit.get("name") or "")[:100],
                                         "public_folder": s.get("folder") or "", "personal_folder": folder}

    # ---- 上行：划线人数
    def up(self, by_path: dict[str, dict]) -> None:
        st, cfg = self.st, self.cfg
        if not cfg.count:
            if st["social"] is not False:
                self.client.put_social(False)
                st["social"] = False
            return
        if st["social"] is False:
            self.client.put_social(True)
            st["social"] = True
        sent = 0
        for path, f in by_path.items():
            self.alive()
            if not path.lower().endswith(".md") or sent >= MAX_UPLOADS_PER_ROUND:
                continue
            rec = st["files"].get(path) or {}
            dest = rec.get("dest") or path
            try:
                full = safe_target(self.vault_real, dest)
                if not os.path.isfile(full) or os.path.getsize(full) > 4 * 1024 * 1024:
                    continue
                text = _read_text(full)
            except (PathRejected, OSError):
                continue
            items = hl.highlights_of(text)
            old = st["hl"].get(path)
            if not items and not (old and old.get("n")):
                continue                                    # 从来没传过、现在也没有：不发请求
            fp = hl.fingerprint(f.get("sha") or "", items)
            if rec.get("newer") and rec.get("newer_sha") == f.get("sha") and not rec.get("hl_guarded"):
                # 刚另存了云端新版：本地划线和云端正文可能对不上，同全 skipped 一样先不传
                st["hl"][path] = {"fp": "", "n": int((old or {}).get("n") or 0), "blocked_fp": fp, "blocked": True}
                rec["hl_guarded"] = True
                st["files"][path] = rec
                continue
            if old and fp in (old.get("fp"), old.get("blocked_fp")):
                continue                                    # 没变；或上次这一份全 skipped / 被拒绝，等文章或划线变了再传
            try:
                out = self.client.put_highlights(path, items)
            except ApiError as e:
                if e.status == 429:
                    raise
                if e.status in (404, 409) or e.code in ("too_many_notes", "document_too_large", "bad_text_encoding"):
                    st["hl"][path] = {"fp": "", "n": int((old or {}).get("n") or 0), "blocked_fp": fp, "blocked": True}   # 这份传不上去：不反复试
                self.err(path, f"上传划线被拒绝：{e.status} {e.code}")
                sent += 1
                SLEEP(PAUSE_BETWEEN_UPLOADS)
                continue
            added, kept = int(out.get("added") or 0), int(out.get("kept") or 0)
            blocked = len(items) > 0 and added == 0 and kept == 0
            if blocked:
                # 危险护栏：这次传了划线、响应里 added 和 kept 都是 0（全部 skipped），整篇替换已经把云端的划线删光了。
                # 下一轮不再传同一份：记下这份指纹，等文章（云端 sha）或划线变了再传
                st["hl"][path] = {"fp": "", "n": 0, "blocked_fp": fp, "blocked": True}
            else:
                st["hl"][path] = {"fp": fp, "n": len(items), "blocked": False}
            self.count["uploaded"] += 1
            if blocked:
                self.err(path, "划线在云端文章里一条都对不上，下一轮不再重复传，等文章或划线变了再传")
            sent += 1
            SLEEP(PAUSE_BETWEEN_UPLOADS)


def _rm(p: str) -> None:
    try:
        os.remove(p)
    except OSError:
        pass


def _personal_subs() -> list[dict]:
    try:
        from core import subscriptions_store
        return [s for s in subscriptions_store.list_all() if isinstance(s, dict) and s.get("url") and s.get("id")]
    except Exception:   # noqa: BLE001  个人订阅读不出来：当作没有，不挡同步
        return []


# ---------------------------------------------------------------- 跑一轮

def _keep_answers(st: dict, cfg: Config) -> None:
    """这一轮期间用户在设置页回答了「同一节目」的提示：别被这一轮手里的旧状态盖掉。"""
    disk = load_state(cfg)
    for k, v in disk["merge"].items():
        cur = st["merge"].get(k)
        if cur and cur.get("status") == "pending" and v.get("status") in ("accepted", "declined"):
            cur["status"] = v["status"]
    st["paused"] = sorted(set(st["paused"]) | set(disk["paused"]))
    st["shared"], st["clips"] = disk["shared"], disk["clips"]       # 用户在阅读页公开、撤回的记录：同步一轮不覆盖

def _client_for(cfg: Config) -> PublicClient:
    key = (cfg.url, cfg.email)
    if _RT["client"] is None or _RT["client_key"] != key:
        kc = _keychain()
        _RT["client"] = PublicClient(cfg.url, cfg.email, lambda: kc.get(cfg.account), TRANSPORT)
        _RT["client_key"] = key
    return _RT["client"]


def run_once(manual: bool = False) -> dict:
    """同步一轮（下行再上行）。没连公共服务器：什么都不做。返回结果摘要。"""
    cfg = config()
    if cfg is None:
        return {"ok": True, "skipped": "not_configured"}
    if not _RUN_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "busy"}
    gen = _RT["gen"]
    try:
        _RT["running"] = True
        _RT["active"] = gen
        st = load_state(cfg)
        if st["halt"] and not manual:
            return {"ok": False, "skipped": "halted", "code": st["halt"]}
        st["halt"] = ""
        result: dict = {"ok": False}
        rnd: Optional[_Round] = None
        try:
            client = _client_for(cfg)
            rnd = _Round(cfg, client, st, gen)
            _RT["phase"] = "读清单"
            tree = client.tree()
            _RT["phase"] = "下载"
            by_path = rnd.down(tree)
            _RT["phase"] = "上传划线"
            rnd.up(by_path)
            result = {"ok": True, "summary": dict(rnd.count), "errors": rnd.errors}
            _RT["fails"] = 0
        except Stopped:
            return {"ok": False, "skipped": "stopped"}
        except LoginFailed:
            st["halt"] = "login_failed"
            result = {"ok": False, "code": "login_failed", "error": "登录失败：邮箱或密码不对。到设置里重新连接"}
        except AccountClosing:
            st["halt"] = "closing"
            result = {"ok": False, "code": "account_closing", "error": "账号在注销中，已停止同步"}
        except KeychainError as e:
            st["halt"] = "login_failed"
            result = {"ok": False, "code": "keychain", "error": f"读钥匙串失败：{e}。到设置里重新连接"}
        except ApiError as e:
            _RT["fails"] += 1
            result = {"ok": False, "code": e.code, "error": f"服务器回应 {e.status} {e.code}", "retry_after": e.retry_after}
        except ClientError as e:
            _RT["fails"] += 1
            result = {"ok": False, "code": "network", "error": str(e)}
        except Exception as e:   # noqa: BLE001  同步线程不能因为意外错误死掉
            _RT["fails"] += 1
            result = {"ok": False, "code": "unexpected", "error": f"意外错误：{type(e).__name__}"}
            log.warning("公共服务器同步：意外错误 %s", type(e).__name__)
        if rnd is not None:
            if rnd.errors and result.get("ok"):
                result["error"] = f"{rnd.count['errors']} 项出错，例如：{rnd.errors[0]}"
        st["last"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ok": bool(result.get("ok")),
                      "error": result.get("error", ""), "code": result.get("code", ""),
                      "summary": result.get("summary") or {}, "errors": result.get("errors") or []}
        with _STATE_LOCK:
            _keep_answers(st, cfg)
            _save_state(st, gen)
        if result.get("ok"):
            c = result["summary"]
            log.info("公共服务器同步完成：新 %d、更新 %d、云端新版 %d、同样 %d、出错 %d、上传划线 %d 篇",
                     c["new"], c["updated"], c["newer"], c["same"], c["errors"], c["uploaded"])
        return result
    finally:
        _RT["running"] = False
        _RT["active"] = None
        _RT["phase"] = ""
        _RUN_LOCK.release()


# ---------------------------------------------------------------- 后台线程

def _loop() -> None:
    first = True
    while True:
        if config() is None:
            break
        _WAKE.wait(FIRST_DELAY if first else 0)
        first = False
        if config() is None:
            break
        manual = _RT["manual"]
        _RT["manual"] = False
        res = run_once(manual=manual)
        if res.get("skipped") == "stopped":
            continue                                        # 断开或重连了：回到开头重新看设置
        delay = float(INTERVAL)
        if not res.get("ok") and not res.get("skipped") and res.get("code") not in ("login_failed", "account_closing", "keychain"):
            delay = max(backoff_seconds(_RT["fails"], INTERVAL), min(float(res.get("retry_after") or 0), INTERVAL))
        _WAKE.clear()
        _WAKE.wait(delay)
        _WAKE.clear()
    _RT["thread"] = None


def start() -> bool:
    """服务启动时调：连着公共服务器才起后台线程。没连就什么都不做。返回是否起了新线程。"""
    if config() is None:
        return False
    t = _RT["thread"]
    if t is not None and t.is_alive():
        return False
    shutil.rmtree(staging_dir(), ignore_errors=True)        # 上次中断留下的临时文件
    t = threading.Thread(target=_loop, name="public-link", daemon=True)
    _RT["thread"] = t
    t.start()
    return True


def trigger() -> bool:
    """「立即同步」：清掉停止状态，马上跑一轮（后台）。"""
    if config() is None:
        return False
    _RT["manual"] = True
    if not start():
        _WAKE.set()
    return True


# ---------------------------------------------------------------- 给设置页的接口（server/hub.py 薄薄转一下）

def status() -> dict:
    """设置页要的状态。没连：只有 configured=False。不碰钥匙串、不碰网络、不读状态文件。"""
    cfg = config()
    if cfg is None:
        return {"configured": False}
    st = load_state(cfg)
    last = st.get("last") or {}
    newer = sum(1 for r in st["files"].values() if r.get("newer"))
    return {"configured": True, "url": cfg.url, "email": cfg.email, "count_highlights": cfg.count,
            "running": bool(_RT["running"]), "phase": _RT["phase"], "halt": st.get("halt") or "",
            "last_at": last.get("at") or "", "last_ok": last.get("ok"), "last_error": last.get("error") or "",
            "summary": last.get("summary") or {}, "notes": st.get("notes") or [], "newer_count": newer,
            "pending_merges": [{"sub_id": k, "name": v.get("name"), "personal_name": v.get("personal_name")}
                               for k, v in st["merge"].items() if v.get("status") == "pending"]}


def connect(url: str, email: str, password: str) -> tuple[dict, int]:
    """设置页「连接」：先用这个密码登录一次，成功才存钥匙串和设置。返回 (JSON, HTTP 状态)。"""
    try:
        clean = core_settings.validate({"public_server": {"url": url, "email": email}})["public_server"]
    except core_settings.SettingsError as e:
        return {"error": "；".join(f"{v}" for v in e.errors.values())}, 400
    url, email = clean["url"], clean["email"]
    if not url or not email:
        return {"error": "请填服务器地址和邮箱"}, 400
    problem = valid_password(password)
    if problem:
        return {"error": problem}, 400
    probe = PublicClient(url, email, lambda: password, TRANSPORT)
    try:
        probe.login()
    except LoginFailed:
        return {"error": "邮箱或密码不对"}, 401
    except AccountClosing:
        return {"error": "账号在注销中"}, 403
    except ClientError as e:
        return {"error": f"连不上公共服务器：{e}"}, 502
    new = Config(url, email, True)
    old = config()
    kc = _keychain()
    try:
        if old and old.account != new.account:
            kc.delete(old.account)
        kc.set(new.account, password)
    except KeychainError as e:
        return {"error": f"存不进钥匙串：{e}"}, 500
    with _STATE_LOCK:
        _RT["gen"] += 1
        _RT["client"], _RT["client_key"] = None, None
        if not _RUN_LOCK.locked():
            shutil.rmtree(staging_dir(), ignore_errors=True)
        if old is None or (old.url, old.email) != (url, email):
            _drop_files()
        try:
            core_settings.save({"public_server": {"url": url, "email": email}})
        except (core_settings.SettingsError, OSError) as e:
            kc.delete(new.account)
            return {"error": f"保存设置失败：{type(e).__name__}"}, 500
    _RT["fails"] = 0
    trigger()
    return status(), 200


def _drop_files() -> None:
    _rm(state_path())
    shutil.rmtree(staging_dir(), ignore_errors=True)


def disconnect() -> dict:
    """断开：停同步，清钥匙串条目、状态文件（令牌只在内存里，一并丢掉）。已下载的文件保留成普通文件。"""
    cfg = config()
    if cfg is None:
        return {"configured": False}
    st = load_state(cfg)
    with _STATE_LOCK:
        _RT["gen"] += 1                                     # 在跑的一轮收手，不再写状态
        try:
            core_settings.save({"public_server": {"url": "", "email": ""}})
        except (core_settings.SettingsError, OSError):
            pass
        _RT["client"], _RT["client_key"] = None, None
    _WAKE.set()
    t = _RT["thread"]
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=5)
    try:
        _keychain().delete(cfg.account)
    except KeychainError as e:
        log.warning("公共服务器断开：钥匙串条目没删掉（%s）", e)
    if st.get("paused"):
        try:
            from core import subscriptions_store
            subscriptions_store.set_auto_check(list(st["paused"]), True)   # 个人版订阅恢复自己抓
        except Exception:   # noqa: BLE001
            pass
    with _STATE_LOCK:
        _drop_files()
    _WAKE.clear()
    return {"configured": False}


def set_counting(enabled: bool) -> dict:
    """设置页「计入『N 人划过』」开关。存设置；连着时马上同步一轮，把开关同步给服务器。"""
    core_settings.save({"public_server": {"count_highlights": bool(enabled)}})
    if config() is not None:
        trigger()
    return status()


def answer_merge(sub_id: str, accept: bool) -> tuple[dict, int]:
    """第一次对上同一个节目时问用户一次。接受：个人版订阅暂停（不删），公共文件下载进个人版的文件夹。"""
    cfg = config()
    if cfg is None:
        return {"error": "没有连公共服务器"}, 400
    with _STATE_LOCK:
        st = load_state(cfg)
        entry = st["merge"].get(sub_id)
        if not entry or entry.get("status") != "pending":
            return {"error": "没有这条待确认的提示"}, 404
        entry["status"] = "accepted" if accept else "declined"
        if accept:
            pid = entry.get("personal_id")
            try:
                from core import subscriptions_store
                subscriptions_store.set_auto_check([pid], False)
            except Exception as e:   # noqa: BLE001
                return {"error": f"暂停个人版订阅失败：{type(e).__name__}"}, 500
            if pid and pid not in st["paused"]:
                st["paused"].append(pid)
        _save_state(st, _RT["gen"])
    trigger()
    return status(), 200


# ---------------------------------------------------------------- 订阅建议（设置页「向公共服务器建议订阅」）

def _call_server(fn) -> tuple[dict, int]:
    """调一次服务器接口，把客户端错误换成 (JSON, HTTP 状态)。话都是给人看的，不含密码和令牌。"""
    cfg = config()
    if cfg is None:
        return {"error": "还没有连接公共服务器"}, 400
    try:
        return fn(_client_for(cfg)), 200
    except LoginFailed:
        return {"error": "登录失败，请重新连接"}, 401
    except AccountClosing:
        return {"error": "账号在注销中"}, 403
    except ApiError as e:
        out = {"error": e.message, "code": e.code}
        if isinstance(e.extra.get("sub_id"), str):
            out["sub_id"] = e.extra["sub_id"]
        return out, e.status if 400 <= e.status < 600 else 502
    except ClientError as e:
        return {"error": f"连不上公共服务器：{e}"}, 502


def suggestions() -> tuple[dict, int]:
    """我提过的建议和处理结果。联网读，不缓存。"""
    return _call_server(lambda c: {"items": c.list_suggestions()})


def suggest(kind: str, url: str, title: str = "", reason: str = "") -> tuple[dict, int]:
    kind, url, title, reason = (str(x or "").strip() for x in (kind, url, title, reason))
    if kind not in ("podcast", "track"):
        return {"error": "种类要选播客或追踪"}, 400
    if not url:
        return {"error": "请填链接"}, 400
    if len(url) > 2000 or len(title) > 200 or len(reason) > 500:
        return {"error": "链接、名字或理由太长"}, 400
    return _call_server(lambda c: c.suggest(kind, url, title, reason))


def withdraw_suggestion(suggestion_id: str) -> tuple[dict, int]:
    sid = str(suggestion_id or "").strip()
    if not sid or len(sid) > 64:
        return {"error": "没有这条建议"}, 404
    return _call_server(lambda c: c.withdraw_suggestion(sid))
