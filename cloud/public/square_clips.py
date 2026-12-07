"""广场里的剪藏副本（Spark Cloud v0.3 第 c 批；temp/cloud-分类订阅和广场-spec.md 4.3、4.4 节）。

三步：建草稿（create_draft）→ 传图（put_image）→ 发布（publish）。最后一个推荐人撤回时副本进回收区（after_withdraw）。
24 小时没发布的草稿由 worker 清掉（purge_drafts）。接口层（cloud/api/square_clips.py）只做请求解析和限速。

位置（都在 <数据根目录>/public/ 下）：
- 草稿：tmp/square/<草稿 id>/clip.md 和报过的图片（tmp/ 是 0700，不在公共库里，/public/tree 列不到）。
- 发布后：vault/Spark/广场/<YYYY-MM>/<YYYYMMDD>_<标题>.md，图片在同目录 attachments/。同一个月的剪藏共用 attachments/：
  同名同内容的图片复用；同名不同内容的另取一个没用过的名字（先试内容 sha256 前 16 位），正文里的图片引用一次换好。
  副本文件头不写账号 id（第 b 批规定不对外露）；建立人只记在 square_items.created_by。
- 草稿落到已有的一篇（existing）时，草稿文件夹里放一个 EXISTING_MARK：这种草稿不收图。发布时那一篇没了，标记去掉，按缺图回 409。
- 每个账号同时最多 MAX_DRAFTS 个没发布的草稿，超了 429 too_many_drafts。
- 同一账号、同一原链接已有没过期的草稿时，建草稿复用它（同一个 id，见 _reuse_draft），不另建、不算 429。
- 回收区：trash/square/<YYYYMMDD-HHMMSS>-<草稿 id>/，放撤下来的 .md 和只有它用的图片。不删文件。

锁：广场锁 state/locks/square.lock（flock，阻塞等，最多 LOCK_TIMEOUT 秒）。写公共库、改 square_items 的状态、
挪草稿文件、清草稿都在这把锁里。不用 worker 的处理锁（worker 处理一轮要拿很久，上传会一直失败）。

square_items 的状态：draft → active（发布）；active/hidden → removed（最后一人撤回）；draft → removed（过期或落到已有的一篇）。
草稿从不改成 active 以外的「占唯一索引」的状态，清草稿只改 removed，撞不上唯一索引。
草稿只有建它的账号能传图、发布：别人的草稿 id 一律当不存在（404）。
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from typing import Callable, Iterator, Optional

from core import annotations, clip_compose
from core import clips as core_clips
from cloud.accounts import recommend
from cloud.accounts.common import new_id, now as _now
from cloud.db.connection import transaction
from cloud.public import library

SQUARE_DIRNAME = "广场"
DRAFTS_DIR = "square"
TRASH_DIR = "trash"
LOCK_NAME = "square.lock"
LOCK_TIMEOUT = 30.0
LOCK_POLL = 0.05
DRAFT_FILE = "clip.md"
ATTACHMENTS = "attachments"

MB = 1024 * 1024
MAX_MARKDOWN = 2 * MB
MAX_IMAGES = 30
MAX_IMAGE = 20 * MB
MAX_TOTAL = 50 * MB
DRAFT_TTL = 24 * 3600
MAX_DRAFTS = 3
EXISTING_MARK = "existing"

IMAGE_NAME_RE = re.compile(r"^[0-9a-f]{16}\.(?:jpg|png|gif|webp)$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[0-9a-f]{6,64}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_H1_RE = re.compile(r"^# (.+?)\s*$", re.M)
_HTTP_RE = re.compile(r"^https?://\S+$", re.I)
# 正文里的图片引用：Markdown 链接、图片的地址部分「](attachments/<名>)」。只认这种，换名也只换这种。
IMAGE_REF_RE = re.compile(r"(?<=\]\()attachments/([0-9a-f]{16}\.(?:jpg|png|gif|webp))(?=[)\s])")

# 找「是公共订阅里已有的文章」：给 link_identity 的结果，回那篇的 path（相对公共库根目录），没有回 None
Lookup = Callable[[str], Optional[str]]


class ClipError(Exception):
    """接口层照 status、code、message 回；need 不是 None 时返回体带上它（409 images_missing）。"""

    def __init__(self, status: int, code: str, message: str, need: Optional[list[str]] = None):
        super().__init__(message)
        self.status, self.code, self.message, self.need = status, code, message, need


class LockTimeout(Exception):
    pass


def _not_found() -> ClipError:
    return ClipError(404, "not_found", "没有这个草稿")


# ---------------------------------------------------------------- 锁和位置

@contextlib.contextmanager
def square_lock(lib: library.PublicLibrary, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    os.makedirs(lib.locks_dir, mode=library.PRIVATE_MODE, exist_ok=True)
    fd = os.open(os.path.join(lib.locks_dir, LOCK_NAME), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout("拿不到广场锁") from None
                time.sleep(LOCK_POLL)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _mkdirs(path: str, mode: int) -> None:
    os.makedirs(path, mode=mode, exist_ok=True)
    if os.path.islink(path) or not os.path.isdir(path):
        raise OSError("不是文件夹")


def draft_dir(lib: library.PublicLibrary, draft_id: str) -> str:
    if not _ID_RE.match(draft_id or ""):
        raise ValueError("草稿 id 不对")
    return os.path.join(lib.tmp_dir, DRAFTS_DIR, draft_id)


def trash_root(lib: library.PublicLibrary) -> str:
    return os.path.join(lib.root, TRASH_DIR)


def _full(lib: library.PublicLibrary, rel: str) -> str:
    return os.path.join(lib.vault_root, *rel.split("/"))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            h = hashlib.sha256()
            for chunk in iter(lambda: f.read(MB), b""):
                h.update(chunk)
            return h.hexdigest()
    except OSError:
        return None


# ---------------------------------------------------------------- 正文

def _front_value(md: str, key: str) -> str:
    v = core_clips.frontmatter(md).get(key, "")
    return v.strip() if isinstance(v, str) else ""


def link_of(md: str) -> str:
    """原链接：文件头 url（剪藏的写法），没有再看 source（规格的写法）；都要是 http(s) 网址，否则空串。"""
    for key in ("url", "source"):
        v = _front_value(md, key)
        if _HTTP_RE.match(v):
            return v
    return ""


def title_of(md: str) -> str:
    t = _front_value(md, "title")
    if not t:
        m = _H1_RE.search(annotations.split_front(md)[1])
        t = m.group(1).strip() if m else ""
    return " ".join(t.split())[:200] or "未命名"


def date_of(md: str) -> str:
    for key in ("published", "date"):
        v = _front_value(md, key)[:10]
        if _DAY_RE.match(v):
            return v
    return ""


def clean_markdown(markdown: str) -> str:
    """服务端收到的正文：文件头不在白名单的键丢掉（不报错）；还有笔记、占位、空正文、没原链接的抛 ClipError。"""
    if not isinstance(markdown, str) or not markdown.strip():
        raise ClipError(400, "bad_request", "缺少 markdown")
    markdown = markdown.replace("\r\n", "\n").replace("\r", "\n")      # 换行先统一，再做下面的判断
    if len(markdown.encode("utf-8", "surrogatepass")) > MAX_MARKDOWN:
        raise ClipError(413, "too_large", f"正文最多 {MAX_MARKDOWN // MB} MB")
    try:
        markdown.encode("utf-8")
    except UnicodeEncodeError:
        raise ClipError(400, "bad_request", "正文要是 UTF-8") from None
    if "\x00" in markdown:
        raise ClipError(400, "bad_request", "正文里不能有空字符")
    if annotations.is_stub(markdown):
        raise ClipError(400, "bad_request", "这篇还没抓到正文，不能推荐")
    md = annotations.share_front(markdown)
    if not annotations.split_front(md)[1].strip():
        raise ClipError(400, "bad_request", "正文是空的，不能推荐")
    if annotations.notes_left(md):
        raise ClipError(400, "has_notes", "先去掉划线和批注再推荐")
    if not link_of(md):
        raise ClipError(400, "no_source", "这篇没有原链接，不能推荐")
    return md


def clean_images(raw, md: str) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ClipError(400, "bad_request", "images 要是列表")
    if len(raw) > MAX_IMAGES:
        raise ClipError(413, "too_large", f"一篇最多 {MAX_IMAGES} 张图")
    out, seen, total = [], set(), 0
    refs = set(IMAGE_REF_RE.findall(md))
    for it in raw:
        if not isinstance(it, dict):
            raise ClipError(400, "bad_request", "images 每一项要是对象")
        name, sha, size = it.get("name"), it.get("sha256"), it.get("size")
        if not isinstance(name, str) or not IMAGE_NAME_RE.match(name):
            raise ClipError(400, "bad_request", "图片名要是 16 位十六进制加 .jpg、.png、.gif、.webp")
        if name in seen:
            raise ClipError(400, "bad_request", "图片名重复了")
        if not isinstance(sha, str) or not _SHA_RE.match(sha):
            raise ClipError(400, "bad_request", "sha256 要是 64 位小写十六进制")
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise ClipError(400, "bad_request", "size 要是正整数")
        if size > MAX_IMAGE:
            raise ClipError(413, "too_large", f"每张图最多 {MAX_IMAGE // MB} MB")
        if name not in refs:
            raise ClipError(400, "bad_request", "正文里没有引用这张图")
        total += size
        if total > MAX_TOTAL:
            raise ClipError(413, "too_large", f"一篇的图片总共最多 {MAX_TOTAL // MB} MB")
        seen.add(name)
        out.append({"name": name, "sha256": sha, "size": size})
    return out


# ---------------------------------------------------------------- 查

def live_by_link(conn: sqlite3.Connection, link_key: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM square_items WHERE link_key = ? AND status IN ('active', 'hidden')",
                        (link_key,)).fetchone()


def _blocked(conn: sqlite3.Connection, path: str) -> bool:
    return conn.execute("SELECT 1 FROM recommend_blocks WHERE path = ?", (path,)).fetchone() is not None


def _own(conn: sqlite3.Connection, me: str, draft_id: str) -> sqlite3.Row:
    if not isinstance(draft_id, str) or not _ID_RE.match(draft_id):
        raise _not_found()
    row = conn.execute("SELECT * FROM square_items WHERE id = ? AND created_by = ?", (draft_id, me)).fetchone()
    if row is None:
        raise _not_found()
    return row


def _target(conn: sqlite3.Connection, link_key: str, lookup: Lookup) -> Optional[str]:
    """已有的同一篇：广场里的副本（被隐藏的抛 409），或公共订阅里的文章。没有回 None。"""
    row = live_by_link(conn, link_key)
    if row is not None:
        if row["status"] == "hidden" or _blocked(conn, row["path"]):
            raise ClipError(409, "recommend_hidden", "这篇被管理员隐藏了")
        return row["path"]
    path = lookup(link_key)
    if path is not None and _blocked(conn, path):
        raise ClipError(409, "recommend_hidden", "这篇被管理员隐藏了")
    return path


def _file_name(title: str, day: datetime.date, n: int) -> str:
    base = clip_compose.file_name(title, day)[:-3]
    suffix = f"_{n}" if n > 1 else ""
    while len((base + suffix + ".md").encode("utf-8")) > library.NAME_MAX_BYTES:
        base = base[:-1]
    return base + suffix + ".md"


def _month_rel(day: datetime.date) -> str:
    return f"Spark/{SQUARE_DIRNAME}/{day.strftime('%Y-%m')}"


def _day(t: int) -> datetime.date:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).date()


def _free_path(conn: sqlite3.Connection, lib: library.PublicLibrary, title: str, day: datetime.date) -> str:
    """新副本的 path：磁盘上没有、square_items 里没有 active/hidden 的、没被管理员整篇隐藏过（recommend_blocks）、
    推荐表里也没有记录的（撤到回收区的旧副本的推荐还留着，新副本不能继承它们）。"""
    folder = _month_rel(day)
    for n in range(1, 1000):
        rel = f"{folder}/{_file_name(title, day, n)}"
        taken = (conn.execute("SELECT 1 FROM square_items WHERE path = ? AND status IN ('active', 'hidden')",
                              (rel,)).fetchone()
                 or conn.execute("SELECT 1 FROM recommend_blocks WHERE path = ?", (rel,)).fetchone()
                 or conn.execute("SELECT 1 FROM recommendations WHERE path = ? LIMIT 1", (rel,)).fetchone())
        if not taken and not os.path.lexists(_full(lib, rel)):
            return rel
    raise ClipError(409, "conflict", "同名的太多了")


# ---------------------------------------------------------------- 第一步：草稿

def create_draft(conn: sqlite3.Connection, lib: library.PublicLibrary, me: str, markdown, note: str, images_raw,
                 lookup: Lookup, now: Optional[int] = None, reuse_only: bool = False) -> Optional[dict]:
    """建草稿。markdown、images 不对抛 ClipError。已有同一篇时 existing 为真、need 为空，path 是那一篇。
    复用了本人没过期的同一原链接草稿时，回包多一个内部键 reused=True（接口层拿掉，不回给客户端）。
    reuse_only：只复用不新建，没有可复用的返回 None（接口层推荐名额满了时用）。"""
    t = _now(now)
    md = clean_markdown(markdown)
    images = clean_images(images_raw, md)
    link = link_of(md)
    key = core_clips.link_identity(link)
    title = title_of(md)
    draft_id = new_id()
    with square_lock(lib):
        reused = _reuse_draft(conn, lib, me, key, md, note, images, link, title, lookup, t)
        if reused is not None:
            return {**reused, "reused": True}
        if reuse_only:
            return None
        open_drafts = conn.execute("SELECT COUNT(*) FROM square_items WHERE created_by = ? AND status = 'draft'"
                                   " AND created_at > ?", (me, t - DRAFT_TTL)).fetchone()[0]
        if open_drafts >= MAX_DRAFTS:
            raise ClipError(429, "too_many_drafts", f"没发布的草稿最多 {MAX_DRAFTS} 个，先发布或等它过期")
        target = _target(conn, key, lookup)
        _precheck(conn, me, target)         # 先算 target 再查：已推荐过那一篇的不算超 500 条
        path = target or f"{_month_rel(_day(t))}/{_file_name(title, _day(t), 1)}"
        d = draft_dir(lib, draft_id)
        _mkdirs(os.path.dirname(d), library.PRIVATE_MODE)
        os.mkdir(d, library.PRIVATE_MODE)
        try:
            _write_atomic(os.path.join(d, DRAFT_FILE), md.encode("utf-8"))
            if target:
                _write_atomic(os.path.join(d, EXISTING_MARK), b"")
            with transaction(conn):
                conn.execute("INSERT INTO square_items (id, path, link_key, kind, title, source, date, created_by,"
                             " created_at, status, images, note) VALUES (?, ?, ?, 'clip', ?, ?, ?, ?, ?, 'draft', ?, ?)",
                             (draft_id, path, key, title, link, date_of(md), me, t,
                              json.dumps(images, ensure_ascii=False), note))
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
    need = [] if target else [i["name"] for i in images]
    return {"id": draft_id, "path": path, "need": need, "existing": target is not None}


def _reuse_draft(conn: sqlite3.Connection, lib: library.PublicLibrary, me: str, key: str, md: str, note: str,
                 images: list[dict], link: str, title: str, lookup: Lookup, t: int) -> Optional[dict]:
    """同一账号、同一原链接已有没过期的草稿：复用它（v0.3.1）。回包丢了客户端重试，不再另建草稿、不算进 MAX_DRAFTS。
    正文、图片清单、附言换成这次的；已传好且 sha256 对得上的图不用重传；过期时间不顺延（created_at 不改）。
    草稿文件夹没了（被清过）就不复用，返回 None 照常新建。调用方已持广场锁。"""
    row = conn.execute("SELECT id, created_at FROM square_items WHERE created_by = ? AND status = 'draft'"
                       " AND link_key = ? AND created_at > ? ORDER BY created_at DESC, id LIMIT 1",
                       (me, key, t - DRAFT_TTL)).fetchone()
    if row is None:
        return None
    draft_id = row["id"]
    d = draft_dir(lib, draft_id)
    if not os.path.isdir(d) or os.path.islink(d):
        return None
    target = _target(conn, key, lookup)
    _precheck(conn, me, target)
    day = _day(row["created_at"])
    path = target or f"{_month_rel(day)}/{_file_name(title, day, 1)}"
    mark = os.path.join(d, EXISTING_MARK)
    with transaction(conn):                 # 先改行再写文件：写文件失败整个回滚，行里还是旧清单
        conn.execute("UPDATE square_items SET path = ?, title = ?, source = ?, date = ?, images = ?, note = ?"
                     " WHERE id = ? AND status = 'draft'",
                     (path, title, link, date_of(md), json.dumps(images, ensure_ascii=False), note, draft_id))
        _write_atomic(os.path.join(d, DRAFT_FILE), md.encode("utf-8"))
        if target:
            _write_atomic(mark, b"")
        elif os.path.lexists(mark):
            os.remove(mark)
    # 新清单里没有的旧图删掉（tmp/ 里的上传残留，不是公共内容；purge_drafts 本来也整个删）。
    # 不删的话反复复用、每次换图名，草稿文件夹会一直变大，绕过一篇 50 MB 的上限。
    keep = {DRAFT_FILE, EXISTING_MARK} | {i["name"] for i in images}
    for name in os.listdir(d):
        full = os.path.join(d, name)
        if name not in keep and (os.path.islink(full) or os.path.isfile(full)):
            os.remove(full)
    need = [] if target else _missing(lib, draft_id, images)
    return {"id": draft_id, "path": path, "need": need, "existing": target is not None}


def _write_atomic(path: str, data: bytes) -> None:
    tmp = f"{path}.{new_id()}.partial"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ---------------------------------------------------------------- 第二步：图片

def put_image(conn: sqlite3.Connection, lib: library.PublicLibrary, me: str, draft_id: str, name: str,
              data: bytes, now: Optional[int] = None) -> dict:
    from cloud.api import filetypes   # 只用它的文件头规则（纯函数）
    row = _own(conn, me, draft_id)
    if row["status"] != "draft" or row["created_at"] <= _now(now) - DRAFT_TTL:
        raise _not_found()
    declared = {i["name"]: i for i in json.loads(row["images"] or "[]")}
    if not isinstance(name, str) or name not in declared:
        raise ClipError(404, "not_found", "第一步没报这张图")
    if os.path.lexists(os.path.join(draft_dir(lib, draft_id), EXISTING_MARK)):
        raise ClipError(409, "conflict", "这篇已经在广场或公共库里，不用传图，直接发布")
    if len(data) > MAX_IMAGE:
        raise ClipError(413, "too_large", f"每张图最多 {MAX_IMAGE // MB} MB")
    if not filetypes.magic_ok(name, data):
        raise ClipError(400, "type_mismatch", "文件内容跟扩展名对不上")
    sha = _sha256(data)
    if sha != declared[name]["sha256"] or len(data) != declared[name]["size"]:
        raise ClipError(400, "sha_mismatch", "图片跟第一步报的 sha256 不一样")
    with square_lock(lib):
        row = _own(conn, me, draft_id)
        if row["status"] != "draft":
            raise _not_found()
        d = draft_dir(lib, draft_id)
        if not os.path.isdir(d) or os.path.islink(d):
            raise _not_found()
        _write_atomic(os.path.join(d, name), data)
    return {"name": name, "sha256": sha}


def _missing(lib: library.PublicLibrary, draft_id: str, images: list[dict]) -> list[str]:
    d = draft_dir(lib, draft_id)
    return [i["name"] for i in images if _file_sha(os.path.join(d, i["name"])) != i["sha256"]]


# ---------------------------------------------------------------- 第三步：发布

def _recommend(conn: sqlite3.Connection, me: str, path: str, note: str, t: int) -> None:
    """在调用方的写事务里记推荐；被拒换成 ClipError（事务由调用方回滚）。"""
    try:
        recommend.post_in_transaction(conn, me, path, note, t)
    except recommend.Hidden:
        raise ClipError(409, "recommend_hidden", "这篇被管理员隐藏了") from None
    except recommend.TooMany:
        raise ClipError(409, "too_many_recommendations", "推荐太多了，先撤回一些") from None
    except recommend.NicknameRequired:
        raise ClipError(403, "nickname_required", "先在设置里填昵称，再推荐") from None


def is_clip_path(conn: sqlite3.Connection, path: str) -> bool:
    """path 是不是广场剪藏副本：square_items 里有 active/hidden 的行，或在 Spark/广场/ 下面（撤到回收区的旧副本）。
    draft、removed 行不算：落到已有文章的草稿行写的是那篇文章的 path，发布或过期后是 removed，不能影响那篇文章。"""
    if isinstance(path, str) and path.startswith(f"Spark/{SQUARE_DIRNAME}/"):
        return True
    return conn.execute("SELECT 1 FROM square_items WHERE path = ? AND status IN ('active', 'hidden')",
                        (path,)).fetchone() is not None


def _clip_active_or_409(conn: sqlite3.Connection, path: str) -> None:
    """path 是广场剪藏副本时，它要是 active、没被整篇隐藏；不是就 409 recommend_hidden。不是剪藏的 path 不管。"""
    if not is_clip_path(conn, path):
        return
    rows = conn.execute("SELECT status FROM square_items WHERE path = ? AND status IN ('active', 'hidden')",
                        (path,)).fetchall()
    if not any(r["status"] == "active" for r in rows) or _blocked(conn, path):
        raise ClipError(409, "recommend_hidden", "这篇被管理员隐藏或已撤下")


def post_on_clip(conn: sqlite3.Connection, lib: library.PublicLibrary, me: str, path: str, note: str,
                 now: Optional[int] = None) -> bool:
    """POST /recommend 推荐广场里的剪藏副本：在广场锁里查它还是 active，再记推荐。返回 created。
    不是 active（被隐藏、撤到回收区）抛 ClipError 409 recommend_hidden；别的拒绝照 recommend.post 抛。"""
    t = _now(now)
    with square_lock(lib):
        _clip_active_or_409(conn, path)
        return recommend.post(conn, me, path, note, now=t)


def publish(conn: sqlite3.Connection, lib: library.PublicLibrary, me: str, draft_id: str, lookup: Lookup,
            now: Optional[int] = None) -> dict:
    """发布草稿，并记上本人的推荐。返回 {"path", "rec_count"}。已发布过的再调一次，结果一样。
    整个过程在广场锁里；draft → active（或 removed）跟推荐在同一个事务，失败一起回滚，文件挪回草稿文件夹。"""
    t = _now(now)
    with square_lock(lib):
        row = _own(conn, me, draft_id)
        if row["status"] == "removed" or (row["status"] == "draft" and row["created_at"] <= t - DRAFT_TTL):
            raise _not_found()
        if row["status"] == "hidden" or (row["status"] == "active" and _blocked(conn, row["path"])):
            raise ClipError(409, "recommend_hidden", "这篇被管理员隐藏了")
        if row["status"] == "active":
            target = row["path"]
            with transaction(conn):
                _recommend(conn, me, target, row["note"], t)
        else:
            target = _target(conn, row["link_key"], lookup)
            mark = os.path.join(draft_dir(lib, draft_id), EXISTING_MARK)
            if target is not None:
                _precheck(conn, me, target)
                _clip_active_or_409(conn, target)
                with transaction(conn):
                    conn.execute("UPDATE square_items SET status = 'removed', removed_at = ? WHERE id = ?"
                                 " AND status = 'draft'", (t, draft_id))
                    _recommend(conn, me, target, row["note"], t)
                shutil.rmtree(draft_dir(lib, draft_id), ignore_errors=True)
            else:
                if os.path.lexists(mark):           # 建草稿时已有的那一篇没了：改成要传图
                    os.remove(mark)
                _precheck(conn, me, None)
                target = _place(conn, lib, row, me, t)
        return {"path": target, "rec_count": recommend.counts(conn, [target])[target]}


def _precheck(conn: sqlite3.Connection, me: str, target: Optional[str]) -> None:
    """写文件之前先查推荐会不会被拒（500 条上限）：免得白挪文件。"""
    if target is not None and conn.execute("SELECT 1 FROM recommendations WHERE account_id = ? AND path = ?"
                                           " AND withdrawn_at IS NULL", (me, target)).fetchone():
        return
    active = conn.execute("SELECT COUNT(*) FROM recommendations WHERE account_id = ? AND withdrawn_at IS NULL"
                          " AND hidden_at IS NULL", (me,)).fetchone()[0]
    if active >= recommend.MAX_ACTIVE:
        raise ClipError(409, "too_many_recommendations", "推荐太多了，先撤回一些")


def _final_names(images: list[dict], att: str) -> dict[str, str]:
    """每张图的最终名字 {报的名字: 最终名字}。已有同名同内容的复用；同名不同内容、或本批里已经给别的图用了的，
    另取一个：先试内容 sha256 前 16 位，再试 sha256(内容 sha + 序号) 前 16 位。"""
    out: dict[str, str] = {}
    used: dict[str, str] = {}                  # 本批已定的最终名 → 内容 sha
    for img in images:
        ext = img["name"][img["name"].rfind("."):]
        cands = [img["name"], img["sha256"][:16] + ext]
        cands += [hashlib.sha256(f"{img['sha256']}:{i}".encode()).hexdigest()[:16] + ext for i in range(1, 50)]
        for name in cands:
            if name in used:
                if used[name] == img["sha256"]:
                    break
                continue
            dest = os.path.join(att, name)
            if os.path.lexists(dest) and _file_sha(dest) != img["sha256"]:
                continue
            break
        else:
            raise ClipError(409, "conflict", "图片重名了，请稍后再试")
        used[name] = img["sha256"]
        out[img["name"]] = name
    return out


def _place(conn: sqlite3.Connection, lib: library.PublicLibrary, row: sqlite3.Row, me: str, t: int) -> str:
    """把草稿放进公共库并记推荐（在广场锁里调）。返回新副本的 path。"""
    draft_id = row["id"]
    images = json.loads(row["images"] or "[]")
    need = _missing(lib, draft_id, images)
    if need:
        raise ClipError(409, "images_missing", "图片还没传完", need=need)
    d = draft_dir(lib, draft_id)
    try:
        with open(os.path.join(d, DRAFT_FILE), "rb") as f:
            md = f.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise _not_found() from None
    day = _day(t)
    rel = _free_path(conn, lib, row["title"], day)
    folder = os.path.dirname(_full(lib, rel))
    att = os.path.join(folder, ATTACHMENTS)
    names = _final_names(images, att)
    md = IMAGE_REF_RE.sub(lambda m: f"{ATTACHMENTS}/{names.get(m.group(1), m.group(1))}", md)   # 一次换完，不会二次替换
    moves, dests = [], set()
    for img in images:
        dest = os.path.join(att, names[img["name"]])
        if not os.path.lexists(dest) and dest not in dests:       # 本批两张同内容的图只挪一张
            moves.append((os.path.join(d, img["name"]), dest))
            dests.add(dest)
    final = [{**img, "name": names[img["name"]]} for img in images]
    staged = os.path.join(d, f"publish.{new_id()}.md")
    _write_atomic(staged, md.encode("utf-8"))
    _mkdirs(folder, library.VAULT_MODE)
    if images:
        _mkdirs(att, library.VAULT_MODE)
    done: list[tuple[str, str]] = []
    try:
        with transaction(conn):
            try:
                n = conn.execute("UPDATE square_items SET status = 'active', path = ?, published_at = ?, images = ?"
                                 " WHERE id = ? AND status = 'draft'",
                                 (rel, t, json.dumps(final, ensure_ascii=False), draft_id)).rowcount
            except sqlite3.IntegrityError:
                raise ClipError(409, "conflict", "同一篇刚被别人放进广场，请再发布一次") from None
            if n != 1:
                raise _not_found()
            for src, dst in moves:
                if os.path.lexists(dst):
                    raise ClipError(409, "conflict", "同名图片刚出现，请再发布一次")
                os.rename(src, dst)
                done.append((src, dst))
            if os.path.lexists(_full(lib, rel)):
                raise ClipError(409, "conflict", "同名文件刚出现，请再发布一次")
            os.rename(staged, _full(lib, rel))
            done.append((staged, _full(lib, rel)))
            _recommend(conn, me, rel, row["note"], t)
    except BaseException:
        for src, dst in reversed(done):          # 挪回草稿文件夹，草稿还能再发布
            with contextlib.suppress(OSError):
                os.rename(dst, src)
        with contextlib.suppress(OSError):
            os.remove(staged)
        raise
    shutil.rmtree(d, ignore_errors=True)
    return rel


# ---------------------------------------------------------------- 隐藏的副本不给下载

def hidden_paths(conn: sqlite3.Connection) -> set[str]:
    """被管理员隐藏的剪藏副本：.md 的 path（status 是 hidden，且没有同 path 的 active 行），加上只被隐藏副本引用的图片
    （同目录 attachments/<名>；有 active 副本也引用的照旧能看）。/public/tree 不列、/public/file 回 404。
    公共订阅的文章被隐藏只从广场去掉，不在这里。"""
    def images(row) -> set[str]:
        folder = row["path"].rsplit("/", 1)[0]
        try:
            return {f"{folder}/{ATTACHMENTS}/{i['name']}" for i in json.loads(row["images"] or "[]")}
        except (ValueError, TypeError, KeyError):
            return set()
    rows = conn.execute("SELECT path, status, images FROM square_items WHERE status IN ('active', 'hidden')").fetchall()
    active_md = {r["path"] for r in rows if r["status"] == "active"}
    active_img = set().union(*(images(r) for r in rows if r["status"] == "active"))
    out: set[str] = set()
    for r in rows:
        if r["status"] == "hidden" and r["path"] not in active_md:
            out.add(r["path"])
            out |= images(r) - active_img
    return out


# ---------------------------------------------------------------- 撤回：最后一个人撤回进回收区

def after_withdraw(conn: sqlite3.Connection, lib: library.PublicLibrary, path: str, now: Optional[int] = None) -> bool:
    """有人撤回推荐以后调：path 是广场里的剪藏副本、而且没有人还推荐着它（没撤回的一条都没有），
    就把 .md 和只有它用的图片移进 public/trash/，状态改 removed。返回是否移走了。不删文件。"""
    if not isinstance(path, str) or not path.startswith(f"Spark/{SQUARE_DIRNAME}/"):
        return False
    t = _now(now)
    with square_lock(lib):
        row = conn.execute("SELECT * FROM square_items WHERE path = ? AND status IN ('active', 'hidden')",
                           (path,)).fetchone()
        if row is None:
            return False
        left = conn.execute("SELECT COUNT(*) FROM recommendations WHERE path = ? AND withdrawn_at IS NULL",
                            (path,)).fetchone()[0]
        if left:
            return False
        folder_rel = path.rsplit("/", 1)[0]
        used = set()
        for other in conn.execute("SELECT images FROM square_items WHERE status IN ('active', 'hidden') AND id != ?"
                                  " AND path LIKE ? ESCAPE '\\'", (row["id"], _like_prefix(folder_rel))):
            used.update(i["name"] for i in json.loads(other["images"] or "[]"))
        stamp = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(trash_root(lib), DRAFTS_DIR, f"{stamp}-{row['id']}")
        _mkdirs(trash_root(lib), library.PRIVATE_MODE)
        _mkdirs(os.path.join(trash_root(lib), DRAFTS_DIR), library.PRIVATE_MODE)
        os.mkdir(dest, library.PRIVATE_MODE)
        moves = []
        src_md = _full(lib, path)
        if os.path.lexists(src_md):
            moves.append((src_md, os.path.join(dest, path.rsplit("/", 1)[1])))
        att = os.path.join(os.path.dirname(src_md), ATTACHMENTS)
        for img in json.loads(row["images"] or "[]"):
            src = os.path.join(att, img["name"])
            if img["name"] not in used and os.path.lexists(src):
                moves.append((src, os.path.join(dest, ATTACHMENTS, img["name"])))
        done = []
        try:
            with transaction(conn):
                conn.execute("UPDATE square_items SET status = 'removed', removed_at = ? WHERE id = ?", (t, row["id"]))
                for src, dst in moves:
                    os.makedirs(os.path.dirname(dst), mode=library.PRIVATE_MODE, exist_ok=True)
                    os.rename(src, dst)
                    done.append((src, dst))
        except BaseException:
            for src, dst in reversed(done):
                with contextlib.suppress(OSError):
                    os.rename(dst, src)
            raise
        return True


def _like_prefix(folder_rel: str) -> str:
    esc = folder_rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "/%"


# ---------------------------------------------------------------- worker：清过期草稿

def purge_drafts(conn: sqlite3.Connection, lib: library.PublicLibrary, now: Optional[int] = None) -> int:
    """24 小时没发布的草稿：状态改 removed（只从 draft 改，不碰唯一索引），tmp/ 里的草稿文件夹删掉
    （还不是公共内容，是上传失败的残留）。库里没有对应草稿、放了超过 24 小时的文件夹一并清掉。返回清了几个草稿。"""
    t = _now(now)
    cut = t - DRAFT_TTL
    n = 0
    with square_lock(lib):
        ids = [r["id"] for r in conn.execute("SELECT id FROM square_items WHERE status = 'draft' AND created_at <= ?",
                                             (cut,))]
        for draft_id in ids:
            with transaction(conn):
                n += conn.execute("UPDATE square_items SET status = 'removed', removed_at = ?"
                                  " WHERE id = ? AND status = 'draft'", (t, draft_id)).rowcount
            shutil.rmtree(draft_dir(lib, draft_id), ignore_errors=True)
        base = os.path.join(lib.tmp_dir, DRAFTS_DIR)
        try:
            names = os.listdir(base)
        except OSError:
            names = []
        for name in names:
            full = os.path.join(base, name)
            if not _ID_RE.match(name) or os.path.islink(full) or not os.path.isdir(full):
                continue
            row = conn.execute("SELECT status FROM square_items WHERE id = ?", (name,)).fetchone()
            if row is not None and row["status"] == "draft":
                continue
            try:
                old = os.lstat(full).st_mtime <= cut
            except OSError:
                continue
            if old:
                shutil.rmtree(full, ignore_errors=True)
    return n
