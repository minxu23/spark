"""保险箱的服务端业务：解锁状态、放进、取出、列表、阅读、模型动作（docs/方案-保险箱.md §4–§8、§11）。

加密格式在 core/vault_box（这里不改它）。这里管：
- Session：服务进程内存里的数据密钥。IDLE_SECONDS 没有保险箱操作就自动锁；status 不算操作（界面轮询不续命）。
  连续输错 FREE_TRIES 次后退避 BACKOFF_START 秒，再错一次加倍，上限 BACKOFF_MAX。解锁成功清零。
  密码和密钥不进日志、异常、响应：这里抛的 VaultUserError 只带给人看的固定文案。
- 包（明文）：一篇文章连同附属数据打成一个 UTF-8 JSON（PACKAGE_FORMAT，格式见方案 §3.4），vault_box 加密成 <id>.spark-enc。
- put_in：读原文和附属数据 → 打包 → write_article（自带读回核对）→ 改处理记录那一行 → 去掉摘录
  → 原文移进废纸篓 → 别处没用的附件移进废纸篓（_commit）→ 清掉其余派生数据（墓碑、.tags.json、折叠综述、
  剪藏索引、全文索引马上删行并在后台清理、相关推荐）。
  _commit 里任何一步出错：倒着撤回、密文删掉，原文件不动；有文件没能从废纸篓放回就留着密文，报错写明在废纸篓哪里。
  其余派生数据清不掉只记警告，不回滚。
- 手机交来的放进、取出、建库、改密码（/api/v1/tasks 的 vault_*）在 core/vault_remote，复用这里的 _gather、_commit、
  _forget、_restore_item。
- take_out：解密 → 写回原路径（被占了加「 2」「 3」）→ 恢复附件、处理记录那一行、标签、摘录 → 读回核对 → 密文移进废纸篓。
- 模型动作（重写摘要、翻译成中文）：只在请求带 confirm 时做；在内存里改明文，结果加密写回同一个 id，不落明文文件。

会读正文的地方一律跳过 Spark/保险箱/（core/layout.is_vault_rel），清单见方案 §11.6。
"""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.parse
from typing import Callable, Optional

from core import clips, layout, vault

IDLE_SECONDS = 600
FREE_TRIES = 5
BACKOFF_START = 30
BACKOFF_MAX = 600

PACKAGE_FORMAT = "spark-vault-item"
PACKAGE_VERSION = 1
# 一篇打包后（附件是 base64，约原大小的 4/3）超过这么大就不放。36 MB：手机直接交的密文 base64 后要装进 51 MB 的请求体
# （core/vault_remote.MAX_BLOB_BYTES = 这个数 + 35 字节的密文头尾），电脑和手机用同一个上限，也远在 GitHub 单文件 95 MB 之下
MAX_PACKAGE_BYTES = 36 * 1024 * 1024
PASSWORD_MAX_CODEPOINTS = 1024

EXCERPTS_NAME = "摘录.md"   # 同 apps/read/server.EXCERPTS_NAME
VAULT_NOTE = "放进了保险箱"   # 处理记录里那一行的 error（不另加键：处理记录的定义里没有，core/manifest.problems 会报）

# 只给测试用：建保险箱用的迭代次数（小于 vault_box.MIN_ITERATIONS 时同时放开弱 KDF）。业务代码和请求都改不了它
TEST_KDF_ITERATIONS: Optional[int] = None


def _box():
    """晚一点 import：cryptography 没装时只有保险箱的接口出错，整个服务照样起得来。"""
    from core import vault_box
    return vault_box


class VaultUserError(Exception):
    """给人看的错误。message 是界面直接显示的中文；status 是建议的 HTTP 状态；extra 并进响应。"""

    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra


DISK_MESSAGE = "笔记库所在的磁盘不支持保险箱需要的写入方式（硬链接），换到 APFS 或 Mac OS 扩展格式的磁盘再用"
_LINK_ERRNOS = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS}


def write_error(e: OSError) -> "VaultUserError":
    """vault_box 写文件出的 OSError → 给人看的错误。_atomic_create 用硬链接：exFAT、部分网络盘不支持，抛 EPERM/ENOTSUP 这类。"""
    if e.errno is None or e.errno in _LINK_ERRNOS:
        return VaultUserError(DISK_MESSAGE, status=500)
    return VaultUserError(f"写入保险箱失败：{e.strerror or type(e).__name__}", status=500)


class VaultLockedError(VaultUserError):
    def __init__(self):
        super().__init__("保险箱已锁，先解锁", status=423, locked=True)


# ---------------------------------------------------------------- 解锁状态

class Session:
    """服务进程里唯一的一份解锁状态。clock 可换（测试）。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._lock = threading.RLock()
        self._key: Optional[bytearray] = None
        self._root = ""
        self._last = 0.0
        self._fails = 0
        self._until = 0.0
        self._meta: dict = {}   # 解锁期间的列表缓存：{id: ((mtime_ns, size), 列表项)}；锁上就清

    # -- 内部

    def _wipe(self) -> None:
        if self._key is not None:
            for i in range(len(self._key)):
                self._key[i] = 0
        self._key = None
        self._root = ""
        self._meta = {}

    def _expire(self, root: str) -> None:
        if self._key is None:
            return
        if self._root != root or self.clock() - self._last >= IDLE_SECONDS:
            self._wipe()

    def _kdf(self) -> dict:
        n = TEST_KDF_ITERATIONS
        if n is None:
            return {}
        return {"allow_weak_kdf": n < _box().MIN_ITERATIONS}

    def _check_backoff(self) -> None:
        wait = self._until - self.clock()
        if wait > 0:
            secs = int(wait + 0.999)
            raise VaultUserError(f"密码输错次数太多，{secs} 秒后再试", status=429, retry_after=secs)

    def _failed(self) -> VaultUserError:
        self._fails += 1
        if self._fails >= FREE_TRIES:
            delay = min(BACKOFF_START * 2 ** (self._fails - FREE_TRIES), BACKOFF_MAX)
            self._until = self.clock() + delay
            return VaultUserError(f"密码不对。输错次数太多，{int(delay)} 秒后再试", status=403, retry_after=int(delay))
        return VaultUserError("密码不对", status=403)

    def _set_key(self, root: str, key: bytes) -> None:
        self._wipe()
        self._key = bytearray(key)
        self._root = root
        self._last = self.clock()
        self._fails = 0
        self._until = 0.0

    # -- 接口

    def status(self, root: str) -> dict:
        """有没有保险箱、锁没锁。不算一次操作，不续自动锁的时间。"""
        root = _real(root)
        with self._lock:
            self._expire(root)
            out = {"exists": _box().exists(root), "locked": self._key is None,
                   "count": len(_box().list_ids(root)), "idle_lock_seconds": IDLE_SECONDS}
            if self._key is not None:
                out["locks_in"] = max(0, int(IDLE_SECONDS - (self.clock() - self._last)))
            wait = self._until - self.clock()
            if wait > 0:
                out["retry_after"] = int(wait + 0.999)
            return out

    def create(self, root: str, password: str) -> None:
        box = _box()
        root = _real(root)
        _check_new_password(password)
        with self._lock:
            if box.exists(root):
                raise VaultUserError("保险箱已经建过了", status=409)
            kw = self._kdf()
            if TEST_KDF_ITERATIONS is not None:
                kw["iterations"] = TEST_KDF_ITERATIONS
            try:
                key = box.create(root, password, **kw)
            except box.VaultExists:
                raise VaultUserError("保险箱已经建过了", status=409) from None
            except OSError as e:
                raise write_error(e) from None
            self._set_key(root, key)   # 建好就是解锁的

    def unlock(self, root: str, password: str) -> None:
        box = _box()
        root = _real(root)
        _check_password_arg(password)
        with self._lock:
            self._check_backoff()
            try:
                key = box.unlock(root, password, **self._kdf())
            except box.WrongPassword:
                raise self._failed() from None
            except box.VaultMissing:
                raise VaultUserError("还没有建保险箱", status=404) from None
            except box.VaultCorrupt:
                raise VaultUserError("保险箱文件坏了，打不开", status=500) from None
            self._set_key(root, key)

    def lock(self) -> None:
        with self._lock:
            self._wipe()

    def change_password(self, root: str, old: str, new: str) -> None:
        box = _box()
        root = _real(root)
        _check_password_arg(old)
        _check_new_password(new)
        with self._lock:
            self._check_backoff()
            try:
                box.change_password(root, old, new, **self._kdf())
            except box.WrongPassword:
                raise self._failed() from None
            except box.VaultMissing:
                raise VaultUserError("还没有建保险箱", status=404) from None
            except box.VaultCorrupt:
                raise VaultUserError("保险箱文件坏了，改不了密码", status=500) from None
            self._fails = 0
            self._until = 0.0
            if self._key is not None and self._root == root:
                self._last = self.clock()

    @contextlib.contextmanager
    def using(self, root: str):
        """一次保险箱操作：拿着锁，给出数据密钥（bytes 副本），算一次操作（续自动锁的时间）。锁着抛 VaultLockedError。"""
        root = _real(root)
        with self._lock:
            self._expire(root)
            if self._key is None:
                raise VaultLockedError()
            self._last = self.clock()
            yield bytes(self._key)
            self._last = self.clock()

    def key_copy(self, root: str) -> bytearray:
        """后台任务（模型动作）用的密钥副本，用完调用方自己清零。锁着抛 VaultLockedError。"""
        with self.using(root) as key:
            return bytearray(key)


SESSION = Session()


def _real(root: str) -> str:
    return os.path.realpath(root or vault.vault_root())


def _check_password_arg(password) -> None:
    if not isinstance(password, str) or not password:
        raise VaultUserError("密码不能为空")
    # 原文和 NFC 之后的 Unicode 码点数都不能超过 1024（手机端同一条约定）
    if len(password) > PASSWORD_MAX_CODEPOINTS or len(unicodedata.normalize("NFC", password)) > PASSWORD_MAX_CODEPOINTS:
        raise VaultUserError("密码太长")


NEW_PASSWORD_ASCII_ERROR = "新密码只收英文键盘的字符（字母、数字、符号）。请切到英文输入（ABC）再输。"


def _check_new_password(password) -> None:
    """设新密码（建保险箱、改密码）时用：只收可打印 ASCII（0x20–0x7E），Mac、手机、服务端三端一致。
    解锁和改密码时的旧密码不走这里，照旧收任何字符，兼容以前设的密码。"""
    _check_password_arg(password)
    if any(not (0x20 <= ord(ch) <= 0x7E) for ch in password):
        raise VaultUserError(NEW_PASSWORD_ASCII_ERROR)


# ---------------------------------------------------------------- 包

def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pack(item: dict) -> bytes:
    return json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def pack_checked(item: dict) -> bytes:
    """pack，超过 MAX_PACKAGE_BYTES 抛错（放进和取出后改写密文都走它）。"""
    plain = pack(item)
    if len(plain) > MAX_PACKAGE_BYTES:
        raise VaultUserError("这篇连图片超过 36 MB，放不进保险箱")
    return plain


def unpack(data: bytes) -> dict:
    """解密后的明文 → 包。格式不认识抛 VaultUserError（不带内容）。"""
    try:
        item = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise VaultUserError("保险箱里这篇的格式不认识", status=500) from None
    return check_item(item)


def check_item(item) -> dict:
    """包（已解析的 JSON）的基本格式核对，不认识抛 VaultUserError。unpack 和手机交来的 vault_take 共用。"""
    if not isinstance(item, dict) or item.get("format") != PACKAGE_FORMAT:
        raise VaultUserError("保险箱里这篇的格式不认识", status=500)
    if not isinstance(item.get("version"), int) or item["version"] > PACKAGE_VERSION:
        raise VaultUserError("保险箱里这篇是更新版本的 Spark 放进去的，这个版本打不开", status=500)
    files = item.get("files")
    if not isinstance(files, list) or not files or not all(
            isinstance(f, dict) and isinstance(f.get("path"), str) and isinstance(f.get("data"), str) for f in files):
        raise VaultUserError("保险箱里这篇的格式不认识", status=500)
    return item


def file_bytes(entry: dict) -> bytes:
    data = base64.b64decode(entry["data"].encode("ascii"), validate=True)
    if entry.get("sha256") and _sha(data) != entry["sha256"]:
        raise VaultUserError("保险箱里这篇的内容核对不上", status=500)
    return data


def article_bytes(item: dict) -> bytes:
    return file_bytes(item["files"][0])


def markdown_of(item: dict) -> str:
    return article_bytes(item).decode("utf-8", errors="replace")


def _meta_of(text: str, rel: str, feed_row: Optional[dict]) -> dict:
    fm = clips.frontmatter(text)
    title = fm.get("title") or ""
    if not title:
        m = re.search(r"^# (.+)$", text, re.M)
        title = m.group(1).strip() if m else os.path.basename(rel)[:-3]
    entry = (feed_row or {}).get("entry") if isinstance((feed_row or {}).get("entry"), dict) else {}
    date = fm.get("published") or fm.get("clipped") or ""
    if not date and isinstance(entry.get("publish_date"), str) and re.fullmatch(r"\d{8}", entry["publish_date"]):
        d = entry["publish_date"]
        date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
    if not date:
        m = re.match(r"(\d{4})(\d{2})(\d{2})", os.path.basename(rel))
        date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""
    source = fm.get("source") or ""
    if not source and clips.is_feed_article(rel):
        source = rel.split("/")[2]
    return {"title": str(title), "date": str(date), "source": str(source),
            "url": str(fm.get("url") or entry.get("url") or "")}


def kind_of(rel: str) -> str:
    if clips.is_paper_path(rel):
        return "paper"
    if clips.is_clip_path(rel):
        return "clip"
    if clips.is_feed_article(rel):
        return "feed"
    return ""


# ---------------------------------------------------------------- 附属数据

_ATTACH_RE = re.compile(r"attachments/([^\s)\]\"'<>|#?]+)")


def attachment_paths(root: str, rel: str, text: str) -> list[str]:
    """这篇提到的、在它自己文件夹 attachments/ 里真有的文件（图片、论文的 PDF 原件）：相对笔记库的路径，排好序。"""
    folder = clips.article_folder(rel)
    base = os.path.realpath(os.path.join(root, *folder.split("/"), "attachments"))
    out = set()
    for m in _ATTACH_RE.finditer(text):
        name = urllib.parse.unquote(m.group(1))
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            continue
        full = os.path.join(base, name)
        if os.path.dirname(os.path.realpath(full)) == base and os.path.isfile(full) and not os.path.islink(full):
            out.add(f"{folder}/attachments/{name}")
    return sorted(out)


def _excerpt_target(rel: str) -> str:
    return f"出处：[[{rel[:-3]}|"


def _split_excerpts(text: str) -> tuple[str, list[str]]:
    """摘录.md → (开头那段, [每条（以「## 」开头，带结尾换行）])。"""
    i = text.find("\n## ")
    if i < 0:
        return text, []
    head, rest = text[:i + 1], text[i + 1:]
    parts = re.split(r"(?m)^(?=## )", rest)
    return head, [p for p in parts if p]


def _take_excerpts(root: str, rel: str) -> tuple[list[str], Optional[str]]:
    """摘录.md 里出处是这篇的几条：(那几条, 去掉它们后的全文；没有要去的是 None)。"""
    path = os.path.join(vault.spark_dir(root), EXCERPTS_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return [], None
    head, entries = _split_excerpts(text)
    mine = [e for e in entries if _excerpt_target(rel) in e]
    if not mine:
        return [], None
    rest = [e for e in entries if _excerpt_target(rel) not in e]
    return mine, head + "".join(rest)


def _take_excerpts_full(root: str, rel: str) -> tuple[list[str], Optional[str], Optional[str]]:
    """同 _take_excerpts，另给摘录.md 的原文（回滚时原样写回）。"""
    path = os.path.join(vault.spark_dir(root), EXCERPTS_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return [], None, None
    mine, rest = _take_excerpts(root, rel)
    return mine, rest, text


_EXCERPT_TIME_RE = re.compile(r"## (\d{4}-\d{2}-\d{2} \d{2}:\d{2})")


def _put_excerpts(root: str, entries: list[str]) -> None:
    """摘录放回摘录.md：按每条标题里的时间插回去（新的在上面）。"""
    from core import atomic
    path = os.path.join(vault.spark_dir(root), EXCERPTS_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = "# 摘录\n\n读的时候摘下来的段落，新的在上面。每条带出处，点链接回到原文。\n"
    head, rows = _split_excerpts(text)
    if not rows and not head.endswith("\n\n"):
        head = head.rstrip("\n") + "\n\n"

    def when(e: str) -> str:
        m = _EXCERPT_TIME_RE.match(e)
        return m.group(1) if m else ""
    for e in entries:
        if not e.endswith("\n"):
            e += "\n"
        at = next((i for i, r in enumerate(rows) if when(r) < when(e)), len(rows))
        if at == len(rows):   # 放在最后：前一条补成空一行隔开，这一条结尾一个换行
            if rows and not rows[-1].endswith("\n\n"):
                rows[-1] = rows[-1] + "\n"
            rows.append(e.rstrip("\n") + "\n")
        else:                 # 夹在中间：结尾空一行
            rows.insert(at, e if e.endswith("\n\n") else e + "\n")
    atomic.write_text(path, head + "".join(rows))


def _feed_row(root: str, rel: str) -> Optional[dict]:
    """信息文章在处理记录里的那一行（深拷贝，带 id），没有返回 None。"""
    from core import manifest as core_manifest
    folder = os.path.join(root, *rel.split("/")[:-1])
    name = rel.rsplit("/", 1)[-1]
    if not os.path.exists(core_manifest.path(folder)):
        return None
    m = core_manifest.load(folder)
    for eid, row in m["entries"].items():
        if isinstance(row, dict) and row.get("relative_path") == name:
            return {"id": eid, "row": copy.deepcopy(row)}
    return None


def _scrub_feed_row(root: str, rel: str, eid: str) -> None:
    """处理记录里那一行改成删掉的样子（以后不再列进新内容），标题、摘要、文件名去掉；id、链接留着认重复。"""
    from core import manifest as core_manifest
    folder = os.path.join(root, *rel.split("/")[:-1])

    def fn(m: dict) -> None:
        row = m["entries"].get(eid)
        if not isinstance(row, dict):
            return
        # 跟 feed_ledger.mark_deleted 写的删除行同样的键（读取方、手机都认），只把带标题、摘要的值清空；
        # deleted_path 写空串（文件名就是标题），放回靠包里存的整行，不靠它
        if isinstance(row.get("entry"), dict) and "title" in row["entry"]:
            row["entry"]["title"] = ""
        if "summary" in row:
            row["summary"] = {}
        row.update(ok=False, no_content=True, deleted=True, deleted_path="", relative_path=None,
                   error=VAULT_NOTE, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    core_manifest.update(folder, fn, ledger=True, create=False)


def _put_feed_row(root: str, rel: str, saved: dict) -> None:
    """放进撤回时：处理记录那一行原样写回（saved 是 _feed_row 读到的那份）。"""
    from core import manifest as core_manifest
    folder = os.path.join(root, *rel.split("/")[:-1])
    eid, row = saved["id"], copy.deepcopy(saved["row"])

    def fn(m: dict) -> None:
        m["entries"][eid] = row
    core_manifest.update(folder, fn, ledger=True, create=False)


def _restore_feed_row(root: str, rel: str, saved: dict) -> bool:
    """取出时把整行放回（文件名按写回的那个）。那一行已经被别的写成正常行了就不动，返回 False。"""
    from core import manifest as core_manifest
    folder = os.path.join(root, *rel.split("/")[:-1])
    eid, row = saved["id"], copy.deepcopy(saved["row"])
    row["relative_path"] = rel.rsplit("/", 1)[-1]

    def fn(m: dict) -> bool:
        cur = m["entries"].get(eid)
        if isinstance(cur, dict) and not cur.get("deleted"):
            return False
        m["entries"][eid] = row
        return True
    return bool(core_manifest.update(folder, fn, ledger=True, create=False))


# ---------------------------------------------------------------- 放进

def _to_trash(full: str, kind: str = "remove") -> str:
    from core import remote_tasks
    return remote_tasks._to_trash(full, kind)


def _put_back(dest: str, full: str) -> None:
    import shutil
    os.makedirs(os.path.dirname(full), exist_ok=True)
    shutil.move(dest, full)


def _warn(warnings: list[str], msg: str) -> None:
    warnings.append(msg)
    try:
        print(f"保险箱：{msg}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def put_in(root: str, key: bytes, rel: str, *, now: Optional[str] = None) -> dict:
    """把一篇文章（rel 相对笔记库：Spark/剪藏/…md、Spark/论文/…md、Spark/信息/<订阅>/…md）放进保险箱。
    返回 {"id", "title", "warnings"}。拿着 clips.DOC_LOCK（信息文章再拿处理记录的锁）。"""
    from core import manifest as core_manifest
    root = _real(root)
    if not isinstance(rel, str) or not kind_of(rel) or layout.is_vault_path(rel):
        raise VaultUserError("只有剪藏、论文、信息订阅里的文章能放进保险箱")
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root or not os.path.isfile(full):
        raise VaultUserError("找不到这篇文章", status=404)
    if not _box().exists(root):
        raise VaultUserError("还没有建保险箱", status=404)
    lock = core_manifest.manifest_lock(os.path.dirname(full)) if clips.is_feed_article(rel) \
        else contextlib.nullcontext()
    with clips.DOC_LOCK, lock:
        return _put_in(root, key, rel, full, now)


def _gather(root: str, rel: str, full: str) -> dict:
    """放进前读齐：原文字节、附件、处理记录那一行、标签、摘录（连同摘录.md 原文，回滚用）。不写任何东西。"""
    from core import tags as core_tags
    with open(full, "rb") as f:
        data = f.read()
    text = data.decode("utf-8", errors="replace")   # 占位剪藏也能放：只是没有正文
    attach = attachment_paths(root, rel, text)
    files = [{"path": rel, "role": "article", "data": _b64(data), "sha256": _sha(data)}]
    for a in attach:
        with open(os.path.join(root, *a.split("/")), "rb") as f:
            b = f.read()
        files.append({"path": a, "role": "pdf" if a.lower().endswith(".pdf") else "image", "data": _b64(b),
                      "sha256": _sha(b)})
    feed_row = None
    if clips.is_feed_article(rel):
        try:
            feed_row = _feed_row(root, rel)
        except Exception:  # noqa: BLE001  处理记录读不出来：不放，免得以后又把它当新内容抓回明文
            raise VaultUserError("这个订阅的处理记录读不出来，先没放") from None
    spark_rel = layout.spark_rel(rel)
    remark = None   # 旁路文件里这一篇的备注（旧写法的信息文章）：随包走，明文记录清掉
    if feed_row:
        try:
            from core import remarks
            note = remarks.peek_item_note(feed_row["id"], root, spark_rel.rsplit("/", 1)[0] if spark_rel else "")
            if note and spark_rel:
                remark = {"id": feed_row["id"], "folder": spark_rel.rsplit("/", 1)[0], "note": note}
        except Exception:  # noqa: BLE001  读不出来就不带；旁路文件里那条原样留着
            remark = None
    try:
        tag_doc = core_tags.load(root)["docs"].get(spark_rel)
    except Exception:  # noqa: BLE001
        tag_doc = None
    excerpts, rest, excerpts_text = _take_excerpts_full(root, rel)
    return {"data": data, "text": text, "attach": attach, "files": files, "feed_row": feed_row,
            "spark_rel": spark_rel, "tag_doc": tag_doc, "remark": remark, "excerpts": excerpts, "excerpts_rest": rest,
            "excerpts_text": excerpts_text}


def _put_in(root: str, key: bytes, rel: str, full: str, now: Optional[str]) -> dict:
    box = _box()
    warnings: list[str] = []
    g = _gather(root, rel, full)
    meta = _meta_of(g["text"], rel, (g["feed_row"] or {}).get("row"))
    item = {"format": PACKAGE_FORMAT, "version": PACKAGE_VERSION, "kind": kind_of(rel), "path": rel, **meta,
            "added_at": now or time.strftime("%Y-%m-%dT%H:%M:%S%z"), "files": g["files"],
            "records": {"feed_row": g["feed_row"], "tags": g["tag_doc"], "excerpts": g["excerpts"],
                        "remark": g.get("remark")}}
    plain = pack_checked(item)
    # 1. 加密写密文，读回核对（vault_box.write_article 自带）
    try:
        file_id = box.write_article(root, key, plain)
    except box.VaultError:
        raise VaultUserError("加密写入后核对不一致，原文没动", status=500) from None
    except OSError as e:
        raise write_error(e) from None
    # 2. 处理记录、摘录改掉，原文和附件移进废纸篓；任何一步出错整个撤回
    _commit(root, rel, full, str(box.article_path(root, file_id)), g, warnings)
    if g.get("remark"):   # 备注已经进了密文：旁路文件里的明文记录清掉
        try:
            from core import remarks
            remarks.take_item_note(g["remark"]["id"], root, g["remark"]["folder"])
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"备注的明文记录没清掉（{e}）")
    # 3. 别的派生数据：清不掉只记警告
    _forget(root, rel, g, warnings)
    return {"id": file_id, "title": meta["title"], "warnings": warnings}


def _commit(root: str, rel: str, full: str, enc: str, g: dict, warnings: list[str]) -> None:
    """密文已经写好（enc）以后：改处理记录那一行 → 去掉摘录 → 原文移进废纸篓 → 别处没用的附件移进废纸篓。
    任何一步出错：倒着撤回（附件、原文从废纸篓放回，摘录.md 写回原文，处理记录那一行写回原样）。
    都撤回了就删掉密文；有文件没能从废纸篓放回就留着密文（那篇只剩这一份明文在废纸篓里），报错写明在废纸篓哪里。"""
    from core import atomic
    undo: list[tuple[str, Callable[[], None]]] = []
    moved: list[tuple[str, str]] = []
    step = ""
    try:
        if g["feed_row"]:
            step = "处理记录里那一行没改成"
            saved = g["feed_row"]
            _scrub_feed_row(root, rel, saved["id"])
            undo.append(("处理记录里那一行", lambda: _put_feed_row(root, rel, saved)))
        if g["excerpts_rest"] is not None:
            step = "摘录没去掉"
            ex_path = os.path.join(vault.spark_dir(root), EXCERPTS_NAME)
            original = g["excerpts_text"]
            atomic.write_text(ex_path, g["excerpts_rest"])
            undo.append(("摘录", lambda: atomic.write_text(ex_path, original)))
        step = "移进废纸篓失败"
        moved.append((_to_trash(full), full))
        keep = _attachments_still_used(root, g["attach"], warnings)
        for a in g["attach"]:
            if a in keep:
                continue
            p = os.path.join(root, *a.split("/"))
            moved.append((_to_trash(p, "edit"), p))
    except BaseException:
        stuck: list[str] = []
        for dest, src in reversed(moved):
            try:
                _put_back(dest, src)
            except Exception:  # noqa: BLE001
                stuck.append(dest)
        not_undone: list[str] = []
        for label, fn in reversed(undo):
            try:
                fn()
            except Exception:  # noqa: BLE001
                not_undone.append(label)
        tail = f"；{'、'.join(not_undone)}没恢复" if not_undone else ""
        if stuck:
            names = "、".join(f"「{os.path.basename(d)}」" for d in reversed(stuck))
            raise VaultUserError(f"{step}，撤回时有文件没能从废纸篓放回，在废纸篓里的 {names}；保险箱里那份留着没删{tail}",
                                 status=500, in_trash=[os.path.basename(d) for d in reversed(stuck)]) from None
        with contextlib.suppress(OSError):
            os.unlink(enc)
        raise VaultUserError(f"{step}，已经撤回，原文没动{tail}", status=500) from None


def _finish_put(root: str, rel: str, hashes: dict, warnings: list[str]) -> None:
    """密文已经在、原文已经不在（上次放进做了一半，或回包没送到）：补做该做的收尾，幂等，跑两次结果相同。
    处理记录那一行、摘录、仍在原处的附件、墓碑（用 hashes.article）、标签、综述、剪藏索引、全文索引。
    拿着 clips.DOC_LOCK（信息文章另拿处理记录的锁）。清不掉的只记警告。"""
    from core import atomic, tags as core_tags
    spark_rel = layout.spark_rel(rel)
    if clips.is_feed_article(rel):
        try:
            row = _feed_row(root, rel)
            if row:
                _scrub_feed_row(root, rel, row["id"])
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"处理记录里那一行没改掉（{e}）")
    try:
        _mine, rest = _take_excerpts(root, rel)
        if rest is not None:
            atomic.write_text(os.path.join(vault.spark_dir(root), EXCERPTS_NAME), rest)
    except Exception as e:  # noqa: BLE001
        _warn(warnings, f"摘录没去掉（{e}）")
    left = []
    for a, sha in sorted((hashes.get("attachments") or {}).items()):
        p = os.path.join(root, *a.split("/"))
        try:
            with open(p, "rb") as f:
                if _sha(f.read()) == sha:
                    left.append(a)
                else:
                    _warn(warnings, f"附件 {os.path.basename(a)} 跟手机上的不是同一份，没动")
        except OSError:
            continue
    keep = _attachments_still_used(root, left, warnings)
    for a in left:
        if a not in keep:
            try:
                _to_trash(os.path.join(root, *a.split("/")), "edit")
            except OSError as e:
                _warn(warnings, f"附件 {os.path.basename(a)} 没移进废纸篓（{e.strerror or e}）")
    try:
        tag_doc = core_tags.load(root)["docs"].get(spark_rel)
    except Exception:  # noqa: BLE001
        tag_doc = None
    _forget(root, rel, {"spark_rel": spark_rel, "data": b"", "article_sha": hashes["article"], "tag_doc": tag_doc},
            warnings)


def _attachments_still_used(root: str, attach: list[str], warnings: list[str]) -> set[str]:
    """原文已经移走以后，笔记库里别的文档还提到的附件（按文件名，规则同 core/vault_media._image_referenced）：留在原处。
    查不了就全部留下。"""
    if not attach:
        return set()
    from core import vault_media
    names = {a.rsplit("/", 1)[-1] for a in attach}
    try:
        used, _skipped = vault_media._image_referenced(root, names)
    except vault_media._Unreadable as e:
        _warn(warnings, f"笔记库里有文档读不出来（{e}），附件都留在原处")
        return set(attach)
    return {a for a in attach if a.rsplit("/", 1)[-1] in used}


def _forget(root: str, rel: str, g: dict, warnings: list[str]) -> None:
    """放进成功以后清派生数据：清不掉只记警告，不回滚。"""
    from core import tags as core_tags
    spark_rel = g["spark_rel"]
    # 墓碑：手机晚到的存不再把明文建回来（同 remote_tasks.delete_file）
    try:
        shas = {g.get("article_sha") or _sha(g["data"])} | clips.known_versions(root, rel)
        if not shas <= clips.deleted_shas(root, rel):   # 补跑时已经记过就不再重复记
            clips.record_deleted(root, rel, shas, clips.seen_keys(root, rel), (), "mac")
    except Exception as e:  # noqa: BLE001
        _warn(warnings, f"墓碑没记上（{e}）")
    if g["tag_doc"] is not None:
        try:
            core_tags.update(root, lambda idx: idx["docs"].pop(spark_rel, None))
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"标签记录没改掉（{e}）")
    _drop_digests(root, spark_rel, warnings)
    if clips.is_clip_path(rel):
        try:
            clips.rebuild_index(root, clips.clip_folder(rel))
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"索引没重写（{e}）")
    _drop_from_search(root, rel, warnings)
    _kick_indexes(root, rel)


def _drop_from_search(root: str, rel: str, warnings: list[str]) -> None:
    """全文索引马上去掉这篇（不等下一次搜索），再在后台清一遍（合并段、截断 WAL），见 search_index.forget_now。"""
    try:
        from core import search_index
        # 同一次放进里改写过的摘录.md、剪藏索引.md 也马上重新入索引（它们的旧分块里有这篇的标题和正文）
        also = [os.path.join(vault.spark_dir(root), EXCERPTS_NAME)]
        if clips.is_clip_path(rel):
            also.append(os.path.join(root, *clips.clip_folder(rel).split("/"), "索引.md"))
        n, _thread = search_index.forget_now(os.path.join(root, *rel.split("/")), vault=root, also=also)
        if n < 0:
            _warn(warnings, "全文索引正忙，这篇等它刷新完再去掉")
    except Exception as e:  # noqa: BLE001
        _warn(warnings, f"全文索引没去掉这篇（{type(e).__name__}），下次搜索前再去")


def _drop_digests(root: str, spark_rel: str, warnings: list[str]) -> None:
    """成员里有这篇的折叠综述（Spark/.fold-digests/*.json）移进废纸篓：里面有它的标题和一句话。下次打开那一组时重写。"""
    import unicodedata
    from core import fold_digest
    folder = fold_digest.digest_dir(root)
    want = unicodedata.normalize("NFC", spark_rel)
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return
    for n in names:
        p = os.path.join(folder, n)
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            members = d.get("members") if isinstance(d, dict) else None
            if isinstance(members, list) and want in {unicodedata.normalize("NFC", m) for m in members
                                                      if isinstance(m, str)}:
                _to_trash(p, "edit")
        except (OSError, ValueError) as e:
            _warn(warnings, f"折叠综述 {n} 没处理（{e}）")


def _kick_indexes(root: str, rel: str) -> None:
    """全文索引下一次搜索前补上（去掉或加回这篇）；相关推荐排一次重算。"""
    try:
        from core import search_index
        search_index.note_changed(os.path.join(root, *rel.split("/")))
    except Exception:  # noqa: BLE001
        pass
    try:
        from core import related_store
        related_store.refresh_async(root)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 列表、阅读

def read_item(root: str, key: bytes, file_id: str) -> dict:
    box = _box()
    root = _real(root)
    try:
        return unpack(box.read_article(root, key, file_id))
    except (ValueError, FileNotFoundError):
        raise VaultUserError("保险箱里没有这篇", status=404) from None
    except box.VaultCorrupt:
        raise VaultUserError("保险箱里这篇解不开（文件坏了）", status=500) from None


def list_items(root: str, key: bytes, cache: Optional[dict] = None) -> list[dict]:
    """[{id, title, date, source, kind, path, url, added_at, size, lacks_summary}]，按放进的时间新到旧。解不开的列成「打不开」。"""
    from core import clip_compose
    box = _box()
    root = _real(root)
    cache = SESSION._meta if cache is None else cache
    out = []
    for fid in box.list_ids(root):
        p = box.article_path(root, fid)
        try:
            st = os.stat(p)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size)
        hit = cache.get(fid)
        if hit and hit[0] == stamp:
            out.append(dict(hit[1]))
            continue
        try:
            item = read_item(root, key, fid)
            row = {"id": fid, "title": item.get("title") or "", "date": item.get("date") or "",
                   "source": item.get("source") or "", "kind": item.get("kind") or "", "path": item.get("path") or "",
                   "url": item.get("url") or "", "added_at": item.get("added_at") or "", "size": st.st_size}
            # 文件里没有「## 摘要」：Mac 菜单叫「写摘要」（条目是解密后才知道，列表缓存跟着条目走）
            row["lacks_summary"] = clip_compose.lacks_summary(markdown_of(item))
        except VaultUserError as e:
            row = {"id": fid, "title": "", "error": e.message, "size": st.st_size, "added_at": ""}
        cache[fid] = (stamp, row)
        out.append(dict(row))
    for gone in set(cache) - {r["id"] for r in out}:
        cache.pop(gone, None)
    return sorted(out, key=lambda r: (r.get("added_at") or "", r["id"]), reverse=True)


def attachment(item: dict, name: str) -> Optional[tuple[str, bytes]]:
    """包里 attachments/<name> 那个附件：(路径, 字节)；没有返回 None。"""
    for f in item["files"][1:]:
        if f["path"].rsplit("/", 1)[-1] == name:
            return f["path"], file_bytes(f)
    return None


# ---------------------------------------------------------------- 取出

def _free_path(root: str, rel: str) -> str:
    """rel 被占了就加「 2」「 3」（.md 前面）。"""
    stem, ext = rel[:-3], ".md"
    cand, n = rel, 2
    while os.path.lexists(os.path.join(root, *cand.split("/"))):
        cand = f"{stem} {n}{ext}"
        n += 1
    return cand


def take_out(root: str, key: bytes, file_id: str) -> dict:
    """取出一篇：写回原路径（被占了加后缀），恢复附件和记录，核对后密文移进废纸篓。返回 {"path", "title", "warnings"}。"""
    root = _real(root)
    with clips.DOC_LOCK:
        return _take_out(root, key, file_id)


def _take_out(root: str, key: bytes, file_id: str) -> dict:
    return _restore_item(root, read_item(root, key, file_id), file_id)


def _restore_item(root: str, item: dict, file_id: str) -> dict:
    """把解密好的包写回笔记库，最后密文移进废纸篓。调用方拿着 clips.DOC_LOCK。item 已过 unpack。"""
    from core import tags as core_tags
    box = _box()
    rel0 = item.get("path")
    if not isinstance(rel0, str) or not kind_of(rel0):
        raise VaultUserError("这篇原来的位置不对，取不出来", status=500)
    files = item["files"]
    data = article_bytes(item)
    warnings: list[str] = []
    rel = _free_path(root, rel0)
    full = os.path.join(root, *rel.split("/"))
    written: list[str] = []
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        _write_new(full, data)
        written.append(full)
        for f in files[1:]:
            b = file_bytes(f)
            p = os.path.realpath(os.path.join(root, *f["path"].split("/")))
            if os.path.commonpath([p, root]) != root:
                continue
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    if fh.read() != b:
                        _warn(warnings, f"附件 {os.path.basename(p)} 原处已有另一份，没盖掉")
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            _write_new(p, b)
            written.append(p)
        # 核对：写回的逐字节一样
        with open(full, "rb") as fh:
            if fh.read() != data:
                raise OSError("写回后核对不一致")
    except BaseException:
        for p in reversed(written):
            with contextlib.suppress(OSError):
                os.unlink(p)
        raise VaultUserError("写回笔记库失败，保险箱里那份没动", status=500) from None
    rec = item.get("records") if isinstance(item.get("records"), dict) else {}
    try:
        clips.clear_deleted(root, rel0)
    except Exception as e:  # noqa: BLE001
        _warn(warnings, f"墓碑没清掉（{e}）")
    if rec.get("feed_row"):
        try:
            if not _restore_feed_row(root, rel, rec["feed_row"]):
                _warn(warnings, "处理记录里那一行已经被改过，没放回")
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"处理记录那一行没放回（{e}）")
    rk = rec.get("remark")
    if isinstance(rk, dict) and isinstance(rk.get("note"), str) and isinstance(rk.get("id"), str):
        try:
            from core import remarks
            remarks.set_item(str(rk.get("folder") or ""), rk["id"], rk["note"], None, root)
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"备注没放回（{e}）")
    if rec.get("tags") is not None:
        spark_rel = layout.spark_rel(rel)
        try:
            core_tags.update(root, lambda idx: idx["docs"].setdefault(spark_rel, rec["tags"]))
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"标签没放回（{e}）")
    if rec.get("excerpts"):
        try:
            _put_excerpts(root, [e for e in rec["excerpts"] if isinstance(e, str)])
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"摘录没放回（{e}）")
    if clips.is_clip_path(rel):
        try:
            clips.rebuild_index(root, clips.clip_folder(rel))
        except Exception as e:  # noqa: BLE001
            _warn(warnings, f"索引没重写（{e}）")
    _kick_indexes(root, rel)
    enc = str(box.article_path(root, file_id))
    if not os.path.exists(enc):   # 手机交来的取出：密文还没同步到电脑
        _warn(warnings, "电脑上没有保险箱里这篇的密文（可能还没同步），没有移进废纸篓的")
    else:
        try:
            _to_trash(enc, "edit")
        except OSError as e:
            _warn(warnings, f"保险箱里那份没移进废纸篓（{e.strerror or e}），现在两边各有一份")
    SESSION._meta.pop(file_id, None)
    return {"path": rel, "title": item.get("title") or "", "warnings": warnings}


def _write_new(path: str, data: bytes) -> None:
    """新建一个文件写入（已存在就抛 FileExistsError），fsync。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def delete(root: str, key: bytes, file_id: str) -> None:
    """删掉保险箱里的一篇：密文移进废纸篓（只能解锁后删，key 只用来核对这篇解得开）。"""
    box = _box()
    root = _real(root)
    read_item(root, key, file_id)
    _to_trash(str(box.article_path(root, file_id)))
    SESSION._meta.pop(file_id, None)


# ---------------------------------------------------------------- 模型动作

ACTIONS = {"resummarize": "重写摘要", "translate": "翻译成中文"}
CONFIRM_MESSAGE = "这篇的正文会发给你配置的模型，确认后再发"


def model_text(root: str, rel: str, text: str, action: str, ask, progress=lambda n, total: None) -> tuple[str, str]:
    """在内存里改一篇（不写文件）：返回 (新全文, 提示)。规则同 core/clip_capture._fill_one。"""
    from core import annotations, clip_capture, clip_compose
    if annotations.is_stub(text):
        raise VaultUserError("这篇正文还没抓到，没法发给模型")
    paper = clips.is_paper_path(rel)
    if action == "translate":
        if clip_capture._old_feed(rel, text):
            from core import track_translate
            if not track_translate.wants_translation(text):
                raise VaultUserError("这篇不用翻译")
            body = track_translate.original_section(text)
            translated, missed = track_translate.translate(body, ask, progress)
            return track_translate.replacing_original(text, translated), (f"有 {missed} 段没译成" if missed else "")
        if not clip_compose.wants_translation(text, paper=paper):
            raise VaultUserError("这篇不用翻译")
        body = clip_compose.body_of(text, paper)
        translated, missed = clip_compose.translate(body, ask, progress)
        return clip_compose.replacing_body(text, translated, paper), (f"有 {missed} 段没译成" if missed else "")
    if action == "resummarize":
        if clip_capture._old_feed(rel, text):
            raise VaultUserError("旧写法的信息文章（「小结」「原文」）还不能重写摘要，只能补翻译")
        used = clip_capture._used_tags(root, clips.article_folder(rel))
        # 文件里还没有摘要：点「重写摘要」等于第一次写，不用高质量模型、不提档（同 clip_capture._fill_one）
        summary = clip_compose.summarize(clip_compose.article_of(text, paper), used, ask,
                                         paper=paper, rewrite=not clip_compose.lacks_summary(text))
        return clip_compose.with_summary(text, summary), ""
    raise VaultUserError("不认识的动作")


def start_model(root: str, file_id: str, action: str, confirm) -> dict:
    """「重写摘要」「翻译成中文」：confirm 不是 true 就不发。任务在剪藏任务位上跑（clip_capture），用 /read/api/clips/<任务 id> 查。"""
    from core import clip_capture, llm_gate
    if action not in ACTIONS:
        raise VaultUserError("不认识的动作")
    if confirm is not True:
        raise VaultUserError(CONFIRM_MESSAGE, need_confirm=True)
    root = _real(root)
    with SESSION.using(root) as key:
        item = read_item(root, key, file_id)
    text = markdown_of(item)
    rel = item["path"]
    if action == "translate" and not clip_capture._old_feed(rel, text):
        from core import clip_compose
        if not clip_compose.wants_translation(text, paper=clips.is_paper_path(rel)):
            raise VaultUserError("这篇不用翻译")
    ask = clip_capture._ask()
    if ask is None:
        raise VaultUserError("没配好模型，去设置里填好再试")
    if clip_capture.ollama_backend() and clip_capture.review_jobs():
        raise VaultUserError("复盘、讨论或追问还在跑，本地模型一次只跑一件事，等它结束再试")
    held = llm_gate.try_hold_for(*llm_gate.default_target())
    if held is None:
        raise VaultUserError(llm_gate.BUSY_MESSAGE, status=409)
    key = SESSION.key_copy(root)
    try:
        try:
            job_id = clip_capture._new_job("准备中", kind="vault")
        except Exception as e:  # noqa: BLE001  任务位被占
            raise VaultUserError(str(e), status=409) from None
        threading.Thread(target=_model_run, args=(job_id, root, key, file_id, action, ask, held),
                         daemon=True).start()
    except BaseException:
        held.__exit__(None, None, None)
        for i in range(len(key)):
            key[i] = 0
        raise
    return clip_capture.status(job_id)


def _model_run(job_id, root, key: bytearray, file_id, action, ask, held) -> None:
    from core import jobs
    box = _box()

    def update(**v):
        jobs.REGISTRY.handle("clips", job_id).update(**v)
    try:
        with held:
            k = bytes(key)
            item = read_item(root, k, file_id)
            before = article_bytes(item)
            label = ACTIONS[action]
            update(phase=f"正在{label}")

            def progress(n, total):
                update(phase=f"正在翻译（{n}/{total}）")
            new_text, note = model_text(root, item["path"], before.decode("utf-8"), action, ask, progress)
            with SESSION._lock, clips.DOC_LOCK:
                latest = read_item(root, k, file_id)
                if article_bytes(latest) != before:
                    raise VaultUserError("这期间这篇改过，结果没写进去，再试一次")
                data = new_text.encode("utf-8")
                latest["files"][0] = dict(latest["files"][0], data=_b64(data), sha256=_sha(data))
                latest.update(_meta_of(new_text, latest["path"], (latest.get("records") or {}).get("feed_row")
                                       and latest["records"]["feed_row"].get("row")))
                try:
                    box.replace_article(root, k, file_id, pack_checked(latest))
                except box.VaultCorrupt:
                    box.replace_article(root, k, file_id, pack(item))   # 核对不上：写回原来那份
                    raise VaultUserError("写回保险箱后核对不一致，已恢复原来那份") from None
                SESSION._meta.pop(file_id, None)
        update(done=True, phase="好了", warning=note)
    except VaultUserError as e:
        update(done=True, phase="没做成", error=e.message)
    except Exception as e:  # noqa: BLE001
        update(done=True, phase="没做成", error=f"{ACTIONS.get(action, '')}没做成：{type(e).__name__}")
    finally:
        for i in range(len(key)):
            key[i] = 0
