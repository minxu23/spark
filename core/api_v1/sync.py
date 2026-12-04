"""/api/v1/sync/：同步接口（docs/电脑端演进方案.md 决定 7、D3；约定见 docs/api-v1.md）。

这里只是传输方式。收不收、冲突、冲突副本、墓碑、废纸篓的规则全在原处，跟数据线同步走同一套：
- 文件树：哪些文件给手机、指纹怎么算，用 core/cable_sync.sync_files、sha_cached、deleted_versions；
- 推送一篇（PUT /sync/file）：拼成数据线发件箱里同样的 save 任务，经 remote_tasks.parse_task、save_file
  （判断在 core/sync_apply）；
- 删除（DELETE /sync/file）：拼成 delete 任务，经 remote_tasks.delete_file（移进废纸篓、记墓碑，不直接删）；
- 附件：论文 PDF 用 cable_sync.receive_pdf，文章图片用 vault_media.receive_image；
- 阅读记录：cable_sync.readlog_events + readlog.merge；
- 一件发件箱任务（POST /sync/item，E2）：purge_images、images、track_item、episode_item 调 remote_tasks 里
  数据线同步就地做的同一批函数；save 走推送一篇的同一条路（X-Spark-Edit 放不下时的退路）；
- 阅读设置（/sync/prefs，E2）：cable_sync.keep_prefs、load_prefs，谁后改用谁的。
写笔记库的那一步拿笔记库同步锁（core/sync_lock，跟数据线、GitHub 同步互斥）；
实际写了什么用 remote_tasks.vault_kinds 收，按种类发「笔记库变了」（来源 api_sync）。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from datetime import datetime

from flask import Response, g, jsonify, request
from werkzeug.exceptions import ClientDisconnected

from core.api_v1 import sandbox
from core.api_v1.errors import ApiError, error_response

log = logging.getLogger(__name__)

SOURCE = "api_sync"               # core/vault_events 的来源名
MAX_NOTE_BYTES = 8 * 1024 * 1024    # 推送一篇的请求体上限；正文另有 remote_tasks.MAX_SAVE_CHARS（200 万字）
MAX_READLOG_BYTES = 4 * 1024 * 1024
READLOG_TOTAL_MAX = 50 * 1024 * 1024        # reading-log.jsonl 超过这么大就不再收（不自动删旧记录）
NOTE_CONFLICTS_MAX_BYTES = 200 * 1024 * 1024  # note-conflicts/ 总量上限：超了不再存冲突副本（不自动删旧副本）
MAX_EDIT_HEADER = 60000           # X-Spark-Edit 的长度上限（http.server 一行请求头最多 64 KB）
MAX_BATCH_FILES = 500
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_BASES = 32                    # 同 remote_tasks.MAX_BASES
LOCK_WAIT_SECONDS = 10            # 等笔记库同步锁最多这么久，等不到回 503
CHUNK = 1 << 20
B64_CHUNK = 3 * 256 * 1024        # 3 的倍数：分块编码的 base64 接起来跟整份编码一样

HASH_HEADER = "X-Content-SHA256"
EDIT_HEADER = "X-Spark-Edit"
BLOB_HEADER = "X-Spark-Blob-Sha"
# X-Spark-Edit 里能放的字段：数据线发件箱 save / delete 任务里除 type、path、content、base、bases 之外的那些，含义不变
SAVE_EDIT_FIELDS = frozenset({"replace", "new", "restore", "key", "cancels", "later", "images", "restored_from",
                              "edited_at"})
DELETE_EDIT_FIELDS = frozenset({"key", "keys", "shas", "edited_at"})

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_ETAG = re.compile(r'\s*"([0-9a-f]{64})"\s*\Z')

_SHA_CACHE: dict[str, dict] = {}   # 笔记库根目录 → {相对路径: [记号, blob sha]}（cable_sync.sha_cached 的格式）
_SHA_LOCK = threading.Lock()


# ---------------------------------------------------------------- 公共

def _root() -> str:
    from core import vault
    root = vault.vault_root()
    if not root:
        raise ApiError(500, "vault_unavailable", "没有设置笔记库")
    return os.path.realpath(root)


def _path_param(*, dot_file: bool = False) -> tuple[str, str]:
    """查询参数 path：(客户端给的相对路径, 沙箱核对过的绝对路径)。"""
    rel = request.args.get("path")
    return rel, sandbox.vault_path(rel, dot_file=dot_file)


def _transient() -> None:
    """这次的 4xx 是传输出错：幂等键不记结果，客户端用同一个键重传。"""
    g.idem_transient = True


@contextlib.contextmanager
def _vault_lock(root: str):
    """拿笔记库同步锁写笔记库。数据线正在打包时会占着锁：最多等 LOCK_WAIT_SECONDS，等不到回 503 让客户端稍后再试。"""
    from core import sync_lock
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        with sync_lock.try_hold(root, "api") as got:
            if got:
                yield
                return
        if time.monotonic() >= deadline:
            raise ApiError(503, "sync_busy", "电脑正在同步笔记库，请稍后再试", {"Retry-After": "5"})
        time.sleep(0.05)


def _recheck(rel: str, full: str) -> None:
    """拿到锁以后再核对一次路径：这期间某一级被换成了符号链接就不写。"""
    if sandbox.vault_path(rel) != full:
        raise ApiError(400, "bad_path", "路径刚变过，请重试")


def _declared_length(cap: int) -> int:
    raw = request.headers.get("Content-Length")
    if raw is None:
        raise ApiError(411, "length_required", "要带 Content-Length")
    raw = raw.strip()
    if not raw.isdigit() or len(raw) > 15:
        raise ApiError(400, "bad_request", "Content-Length 写法不对")
    n = int(raw)
    if n > cap:
        raise ApiError(413, "payload_too_large", f"超过 {cap // (1024 * 1024)}MB 上限")
    return n


def _client_hash() -> str:
    h = (request.headers.get(HASH_HEADER) or "").strip()
    if not _HEX64.match(h):
        raise ApiError(400, "bad_hash", f"要带 {HASH_HEADER}：请求体的 SHA-256，64 位小写十六进制")
    return h


def _read_body(n: int, sink) -> str:
    """按块读 n 个字节的请求体，每块交给 sink，返回整份的 SHA-256。不足 n 个字节：传输出错（400，可以重试）。"""
    h = hashlib.sha256()
    got = 0
    stream = request.stream
    while got < n:
        try:
            chunk = stream.read(min(CHUNK, n - got))
        except ClientDisconnected:   # werkzeug：连接断了、没读满 Content-Length
            chunk = b""
        if not chunk:
            break
        h.update(chunk)
        sink(chunk)
        got += len(chunk)
    if got != n:
        _transient()
        raise ApiError(400, "incomplete_body", "请求体没传完，请重传")
    return h.hexdigest()


def _check_hash(got: str, want: str) -> None:
    if got != want:
        _transient()
        raise ApiError(400, "hash_mismatch", "请求体跟内容哈希对不上，可能没传完，请重传")


def _if_match() -> list[str]:
    """If-Match：手机改之前那一版（或那几版）的 SHA-256，写成带引号的 ETag，逗号分隔。对应发件箱任务里的 bases。"""
    raw = request.headers.get("If-Match")
    if raw is None:
        return []
    out: list[str] = []
    for item in raw.split(","):
        m = _ETAG.match(item)
        if not m:
            raise ApiError(400, "bad_if_match", 'If-Match 应该是带引号的 SHA-256（64 位小写十六进制），逗号分隔，不收 * 和 W/')
        if m.group(1) not in out:
            out.append(m.group(1))
    if len(out) > MAX_BASES:
        raise ApiError(400, "bad_if_match", f"If-Match 最多 {MAX_BASES} 个")
    return out


def _edit_header(allowed: frozenset) -> dict:
    """X-Spark-Edit：一个 JSON 对象（只用 ASCII，非 ASCII 字符写成 \\uXXXX），放发件箱任务里的其余字段。"""
    raw = request.headers.get(EDIT_HEADER)
    if raw is None:
        return {}
    if len(raw) > MAX_EDIT_HEADER or any(not 0x20 <= ord(c) <= 0x7E for c in raw):
        raise ApiError(400, "bad_edit_header", f"{EDIT_HEADER} 太长，或者有非 ASCII 字符（要写成 \\uXXXX）")
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        raise ApiError(400, "bad_edit_header", f"{EDIT_HEADER} 应该是一个 JSON 对象")
    extra = sorted(set(obj) - allowed)
    if extra:
        raise ApiError(400, "bad_edit_header", f"{EDIT_HEADER} 里有不收的字段：{', '.join(extra)[:200]}")
    return obj


def _on_disk(root: str, rel: str, listings: dict) -> bool:
    """rel 的每一段都是磁盘上的实际名字（逐字相同，不靠文件系统不分大小写、不分 NFC/NFD 去认）。
    listings：{文件夹: 里面的名字}，同一个请求里共用，批量下载不重复列同一个文件夹。"""
    cur = root
    for p in rel.split("/"):
        names = listings.get(cur)
        if names is None:
            try:
                names = listings[cur] = frozenset(os.listdir(cur))
            except OSError:
                return False
        if p not in names:
            return False
        cur = os.path.join(cur, p)
    return True


def _readable(root: str, rel: str, full: str, listings: dict | None = None) -> None:
    """下载只给同步范围里的文件（跟数据线拷给手机的一样）。客户端写的路径和解开符号链接后的真实路径都要在范围里。
    两道：
    1. 按写法：cable_sync.is_synced_path（不分大小写、NFC/NFD，宁可多拒）；
    2. 按磁盘：两条路径的每一段都要是磁盘上的实际名字。APFS 不分大小写，macOS 的 realpath 也不把大小写改成磁盘上的写法，
       不核对的话 .EDITS.JSON、LOGS/ 这类换了写法的路径能读到同步范围外的文件。"""
    from core import cable_sync
    listings = {} if listings is None else listings
    real_rel = os.path.relpath(full, root).replace(os.sep, "/")
    if not (cable_sync.is_synced_path(rel) and cable_sync.is_synced_path(real_rel)
            and _on_disk(root, rel, listings) and _on_disk(root, real_rel, listings)):
        raise ApiError(404, "file_not_found", "没有这个文件，或者它不在同步范围里")


def _open_in_vault(root: str, full: str) -> tuple[int, os.stat_result]:
    """从笔记库根目录起逐级打开（每一级 O_NOFOLLOW），防核对之后某一级被换成符号链接。只收普通文件。"""
    parts = os.path.relpath(full, root).split(os.sep)
    missing = ApiError(404, "file_not_found", "没有这个文件")
    try:
        dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        raise missing from None
    fd = -1
    try:
        for p in parts[:-1]:
            nfd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        st = os.fstat(fd)
    except OSError:
        if fd >= 0:
            os.close(fd)
        raise missing from None
    finally:
        os.close(dfd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise missing
    return fd, st


def _blob_prefix(size: int) -> "hashlib._Hash":
    h = hashlib.sha1()
    h.update(b"blob %d\0" % size)
    return h


# ---------------------------------------------------------------- 读

def tree():
    """GET /sync/tree：要同步的文件清单（规则同数据线清单 .spark-cable.json），加上墓碑。"""
    from core import cable_sync
    root = _root()
    files = []
    plain: dict[str, list] = {}
    with _SHA_LOCK:
        cache = _SHA_CACHE.setdefault(root, {})
        for rel, src, st in cable_sync.sync_files(root):
            try:
                sha = cable_sync.sha_cached(rel, src, st, cache)
            except FileNotFoundError:   # 列出来以后刚被移走
                continue
            files.append({"path": rel, "sha": sha, "size": st.st_size, "mtime_ms": st.st_mtime_ns // 1_000_000})
            plain[rel] = [sha, st.st_size]
        for k in [k for k in cache if k not in plain]:
            del cache[k]
    files.sort(key=lambda f: f["path"])
    out = {
        "version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": files,
        "deleted": cable_sync.deleted_versions(root, plain),
    }
    # 笔记库搬过家（分层，docs/笔记库分层方案.md §3.3）：带上别名表，新版手机按它改自己排队的任务、已读、待确认的行。
    # 老版手机不认这一项。没有别名表时不带，回答跟原来一样
    from core import vault_moves
    moves = vault_moves.public()
    if moves:
        out["moves"] = moves
    return jsonify(out)


def get_file():
    """GET /sync/file?path=…：下载一个文件（流式）。ETag 是内容的 SHA-256，X-Spark-Blob-Sha 是文件树里的 sha。"""
    root = _root()
    rel, full = _path_param(dot_file=True)
    _readable(root, rel, full)
    fd, st = _open_in_vault(root, full)
    f = os.fdopen(fd, "rb")
    try:
        size = st.st_size
        h256, blob, n = hashlib.sha256(), _blob_prefix(size), 0
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h256.update(chunk)
            blob.update(chunk)
            n += len(chunk)
        if n != size:
            raise ApiError(503, "file_changing", "文件正在被改写，请稍后再试", {"Retry-After": "2"})
        f.seek(0)
    except BaseException:
        f.close()
        raise

    def body():
        try:
            left = size
            while left > 0:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk
        finally:
            f.close()

    return Response(body(), status=200, mimetype="application/octet-stream", headers={
        "ETag": f'"{h256.hexdigest()}"', BLOB_HEADER: blob.hexdigest(), "Content-Length": str(size),
        "Content-Disposition": "attachment"})


def get_files():
    """POST /sync/files {"paths": […]}：批量下载。流式返回一个 JSON：{"files": [{path, data(base64), size, sha, sha256}
    或 {path, error}]}。按清单里的顺序。"""
    root = _root()
    body = request.get_json(silent=True)
    paths = body.get("paths") if isinstance(body, dict) else None
    if not isinstance(paths, list) or not paths or len(paths) > MAX_BATCH_FILES \
            or not all(isinstance(p, str) for p in paths):
        raise ApiError(400, "bad_request", f"paths 应该是 1 到 {MAX_BATCH_FILES} 个相对路径")
    plan: list[tuple[str, str]] = []
    total = 0
    listings: dict = {}
    for rel in dict.fromkeys(paths):
        full = sandbox.vault_path(rel, dot_file=True)
        try:
            _readable(root, rel, full, listings)
        except ApiError:
            plan.append((rel, ""))
            continue
        try:
            total += os.stat(full).st_size
        except OSError:
            pass
        plan.append((rel, full))
    if total > MAX_BATCH_BYTES:
        raise ApiError(413, "payload_too_large", f"这一批文件加起来超过 {MAX_BATCH_BYTES // (1024 * 1024)}MB，请分几批要")

    def entry_error(rel: str, code: str) -> str:
        return json.dumps({"path": rel, "error": code}, ensure_ascii=False)

    def gen():
        sent = 0
        yield '{"files":['
        for i, (rel, full) in enumerate(plan):
            sep = "," if i else ""
            if not full:
                yield sep + entry_error(rel, "not_found")
                continue
            try:
                fd, st = _open_in_vault(root, full)
            except ApiError:
                yield sep + entry_error(rel, "not_found")
                continue
            with os.fdopen(fd, "rb") as f:
                size = st.st_size
                if sent + size > MAX_BATCH_BYTES:   # 核对之后文件变大了
                    yield sep + entry_error(rel, "too_large")
                    continue
                yield sep + '{"path":' + json.dumps(rel, ensure_ascii=False) + ',"data":"'
                h256, blob, n = hashlib.sha256(), _blob_prefix(size), 0
                while n < size:
                    chunk = f.read(min(B64_CHUNK, size - n))
                    if not chunk:
                        break
                    h256.update(chunk)
                    blob.update(chunk)
                    n += len(chunk)
                    yield base64.b64encode(chunk).decode("ascii")
                sent += n
                if n != size:   # 读的时候被就地截短了：这一项不给指纹，客户端重新要
                    yield '","size":%d,"error":"changed"}' % n
                    continue
                yield '","size":%d,"sha":"%s","sha256":"%s"}' % (n, blob.hexdigest(), h256.hexdigest())
        yield "]}"

    return Response(gen(), status=200, mimetype="application/json")


def get_readlog():
    """GET /sync/readlog：电脑上的阅读记录（一行一条 JSON，含之前收到的手机记录）。数据线带给手机的也是这一份。"""
    from core import readlog
    try:
        f = open(readlog.log_path(), "rb")
    except FileNotFoundError:
        return Response(b"", status=200, mimetype="application/x-ndjson")

    def body():
        with f:
            yield from iter(lambda: f.read(CHUNK), b"")

    return Response(body(), status=200, mimetype="application/x-ndjson")


# ---------------------------------------------------------------- 写

def _conflict_message(op: str, kind: str) -> str:
    if op == "delete":
        return "电脑上这篇在手机删之前又改过，没删"
    if kind == "taken":
        return "电脑上这个名字已经是另一篇了，没覆盖。手机上的版本存成了冲突副本，请换个名字重交"
    return "电脑上这篇在手机改之后又变过，没覆盖。手机上的版本存成了冲突副本"


def _task_error(e, op: str, rel: str):
    """remote_tasks.TaskError → HTTP。kind 的含义同数据线结果里的 kind。"""
    if e.kind in ("conflict", "taken"):
        g.idem_final = True   # 冲突副本已经存了：同一个键重放回同样的 409，不再存第二份
        body = {"error": {"code": e.kind, "message": _conflict_message(op, e.kind)}, "path": rel}
        copy = getattr(e, "conflict_copy", "")
        if copy:
            body["conflict_copy"] = "note-conflicts/" + os.path.basename(copy)
        resp = jsonify(body)
        resp.status_code = 409
        return resp
    if e.kind == "conflicts_full":
        return error_response(507, "conflicts_full",
                              f"电脑上的冲突副本已经超过 {NOTE_CONFLICTS_MAX_BYTES // (1024 * 1024)}MB，这次没存。"
                              "请先在电脑上处理掉 note-conflicts 里的旧副本，再重试")
    if e.kind == "gone":
        return error_response(410, "gone", "电脑上已经没有这篇了（删了、移进了废纸篓），这次没存")
    return error_response(422, "rejected", str(e) or "电脑收不了这份内容")


IMAGE_WORKERS = 2           # 推送后补下图片的工作线程数（固定）
IMAGE_QUEUE_MAX = 64        # 排队等下的文章数上限；满了丢掉这一篇，记日志
# 全进程一份：queue 是排队的 (笔记库根目录, 待下的那份)，threads 是已经起来的工作线程
_IMAGES: dict = {"queue": None, "threads": [], "lock": threading.Lock()}


def _image_worker(q: "queue.Queue") -> None:
    from core import remote_tasks, sync_lock
    while True:
        root, pending = q.get()
        kinds: set = set()
        try:
            with remote_tasks.vault_kinds() as kinds:
                guard = lambda: sync_lock.hold(root, "api")  # noqa: E731
                if "task" in pending:   # /sync/item 交来的 images 任务：整件交给 save_images（同数据线的 _save_one）
                    remote_tasks.save_images(pending["task"], write_guard=guard)
                else:                   # PUT /sync/file 收下的文章带的图
                    remote_tasks._images_after_save(pending, write_guard=guard)
        except Exception:  # noqa: BLE001  图没下成不影响已经收下的文章
            log.exception("api/v1 推送后补下图片出错")
        finally:
            remote_tasks.notify_written(SOURCE, kinds)
            q.task_done()


def _image_queue() -> "queue.Queue":
    """拿到下图队列；工作线程不够 IMAGE_WORKERS 个就补起来。"""
    import queue as queue_mod
    with _IMAGES["lock"]:
        if _IMAGES["queue"] is None:
            _IMAGES["queue"] = queue_mod.Queue(maxsize=IMAGE_QUEUE_MAX)
        q = _IMAGES["queue"]
        _IMAGES["threads"] = [t for t in _IMAGES["threads"] if t.is_alive()]
        while len(_IMAGES["threads"]) < IMAGE_WORKERS:
            t = threading.Thread(target=_image_worker, args=(q,), name="api-sync-images", daemon=True)
            t.start()
            _IMAGES["threads"].append(t)
        return q


def _queue_images(root: str, later: list) -> int:
    """later 里每一项是 save_file 留下的待下的那份（{root, images}），或 {"task": images 任务}（/sync/item）。
    推送收下的文章带的图：放开锁以后交给固定的几个工作线程按地址下（同数据线：下图联网，不拿着同步锁）。
    队列满了：这一篇的图不下，只把原地址记进来源表（打开文章时按表补下，同 save_file 出错时的做法），记日志。
    返回排上队的有几张图。"""
    import queue as queue_mod
    from core import clips
    q = _image_queue()
    queued = 0
    for pending in later:
        images = (pending.get("task") or pending).get("images") or {}
        try:
            q.put_nowait((root, pending))
            queued += len(images)
        except queue_mod.Full:
            log.warning("api/v1 下图队列满了（%d 篇），这一篇的 %d 张图这次不下，原地址记进来源表",
                        IMAGE_QUEUE_MAX, len(images))
            try:
                with _vault_lock(root):
                    clips.record_image_sources(pending.get("root") or root, images)
            except Exception:  # noqa: BLE001  只是记账
                log.exception("api/v1 记图片来源表出错")
    return queued


def _apply(op: str, raw: dict, full: str, bases: list[str]):
    """把拼好的发件箱任务交给 remote_tasks（规则在 core/sync_apply），拿着笔记库同步锁。"""
    from core import clips, remote_tasks, search_index, sync_apply
    root = _root()
    rel = raw["path"]
    later: list = []
    kinds: set = set()
    cap = sync_apply.CONFLICTS_CAP.set(NOTE_CONFLICTS_MAX_BYTES)
    try:
        with remote_tasks.vault_kinds() as kinds:
            with _vault_lock(root):
                _recheck(rel, full)
                task = remote_tasks.parse_task(raw)   # 放回原处的 cancels 会在这里记账，所以也在锁里
                if op == "save":
                    with remote_tasks.images_later() as later:
                        text = remote_tasks.save_file(task)
                else:
                    if bases:
                        # 数据线的删除任务不比基准版本（parse_task 去掉了）；接口上带了 If-Match 就比
                        task["base"], task["bases"] = bases[0], bases
                    text = remote_tasks.delete_file(task)
    except remote_tasks.TaskError as e:
        return _task_error(e, op, rel)
    except clips.JournalError:
        return error_response(422, "rejected", "电脑上这篇的修改记录读不了，这次没存")
    finally:
        sync_apply.CONFLICTS_CAP.reset(cap)
        if kinds:
            search_index.mark_dirty()
        remote_tasks.notify_written(SOURCE, kinds)
    out = {"ok": True, "path": rel, "result": text}
    if task.get("path") and task["path"] != rel:   # 按别名表换到了新路径（笔记库搬过家）：告诉手机实际写在哪
        out["actual_path"] = task["path"]
    if task.get("_applied_sha"):
        out["applied_sha"] = task["_applied_sha"]
    if later:
        out["images_pending"] = _queue_images(root, later)
    return jsonify(out)


def put_file():
    """PUT /sync/file?path=…：推送一篇（请求体是正文 UTF-8 原文）。见 docs/api-v1.md。"""
    rel, full = _path_param()
    n = _declared_length(MAX_NOTE_BYTES)
    want = _client_hash()
    bases = _if_match()
    edit = _edit_header(SAVE_EDIT_FIELDS)
    buf = bytearray()
    _check_hash(_read_body(n, buf.extend), want)
    try:
        text = bytes(buf).decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(400, "bad_encoding", "正文要是 UTF-8") from None
    raw = dict(edit, type="save", path=rel, content=text)
    if bases:
        raw["base"], raw["bases"] = bases[0], bases
    return _apply("save", raw, full, bases)


put_file.idempotency_body = False
put_file.idempotency_headers = (HASH_HEADER, "Content-Length", "If-Match", EDIT_HEADER)


def delete_file():
    """DELETE /sync/file?path=…：删一篇（移进废纸篓、记墓碑，不直接删）。"""
    rel, full = _path_param()
    bases = _if_match()
    edit = _edit_header(DELETE_EDIT_FIELDS)
    return _apply("delete", dict(edit, type="delete", path=rel), full, bases)


delete_file.idempotency_headers = ("If-Match", EDIT_HEADER)


def post_attachment():
    """POST /sync/attachment?path=…：上传论文 PDF 或文章图片（请求体是文件原样的字节）。只新建，不覆盖。"""
    from core import cable_sync, clips, remote_tasks, sources, vault_media
    rel, full = _path_param()
    if clips.pdf_path_ok(rel):
        is_pdf, cap = True, sources.PDF_MAX_BYTES
    elif clips.image_key_ok_for(vault_media.image_folder(rel), rel):
        is_pdf, cap = False, clips.MAX_IMAGE_BYTES
    else:
        raise ApiError(400, "bad_path", "只收 Spark/论文/attachments/<16 位十六进制>.pdf 和文章文件夹 attachments/ 下的图片")
    n = _declared_length(cap)
    want = _client_hash()
    # 先收进 ~/.spark 下的临时文件（不在笔记库里）：没传完、哈希不对时笔记库里什么都不留
    folder = os.path.join(cable_sync._spark_home(), "sync-uploads")
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out:
            got = _read_body(n, out.write)
        _check_hash(got, want)
        root = _root()
        kinds: set = set()
        try:
            with remote_tasks.vault_kinds() as kinds:
                with _vault_lock(root):
                    _recheck(rel, full)
                    existed = os.path.lexists(full)
                    if is_pdf:
                        text = cable_sync.receive_pdf(root, rel, tmp)
                        created = not existed and os.path.isfile(full)
                    else:
                        text, created = vault_media.receive_image(root, rel, tmp)
                    if created:
                        remote_tasks.wrote("edit")
        except (cable_sync.PdfRejected, vault_media.ImageRejected) as e:
            return error_response(422, "rejected", f"没收下：{e}")
        finally:
            remote_tasks.notify_written(SOURCE, kinds)
        return jsonify({"ok": True, "path": rel, "result": text, "created": created})
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)


post_attachment.idempotency_body = False
post_attachment.idempotency_headers = (HASH_HEADER, "Content-Length")


def post_readlog():
    """POST /sync/readlog：手机的阅读记录，一行一条 JSON（跟手机写进 readlog/*.jsonl 的一样）。按 id 去重合并。"""
    from core import cable_sync, readlog
    n = _declared_length(MAX_READLOG_BYTES)
    want = _client_hash()
    try:
        have = os.path.getsize(readlog.log_path())
    except OSError:
        have = 0
    if have + n > READLOG_TOTAL_MAX:
        raise ApiError(507, "readlog_full",
                       f"电脑上的阅读记录已经超过 {READLOG_TOTAL_MAX // (1024 * 1024)}MB，这次没收。"
                       "请在电脑上整理一下 reading-log.jsonl 再重试")
    buf = bytearray()
    _check_hash(_read_body(n, buf.extend), want)
    events = cable_sync.readlog_events(bytes(buf).decode("utf-8", "replace").splitlines())
    return jsonify({"ok": True, "received": len(events), "added": readlog.merge(events)})


# 指纹不读请求体（幂等存储读整份请求体时不看上限），用客户端给的内容哈希代替
post_readlog.idempotency_body = False
post_readlog.idempotency_headers = (HASH_HEADER, "Content-Length")


# ---------------------------------------------------------------- 一件发件箱任务（E2）

# /sync/item 收的任务类型：数据线发件箱里非文件推送的那几种，加上 save（X-Spark-Edit 放不下时的退路，
# 例如几十张图的 images）。别的（link、check、report……）是要电脑跑的任务，走任务接口
ITEM_TYPES = ("save", "purge_images", "images", "track_item", "episode_item")
MAX_ITEM_BYTES = 16 * 1024 * 1024   # 一期节目的文字记录加整理稿最多各 150 万字（remote_tasks.MAX_EPISODE_CHARS）


def _item_paths(body: dict) -> list[str]:
    """任务里要过路径沙箱的路径（客户端给的写法）。不是字符串的不在这里管，由 parse_task 拒收（422）。"""
    kind = body["type"]
    out: list[str] = []

    def add(v) -> None:
        if isinstance(v, str):
            out.append(v)

    if kind in ("save", "purge_images", "images"):
        add(body.get("path"))
    if kind == "purge_images" and isinstance(body.get("images"), list):
        for v in body["images"]:
            add(v)
    if kind in ("images", "save", "track_item") and isinstance(body.get("images"), dict):
        for k in body["images"]:
            add(k)
    if kind in ("track_item", "episode_item"):
        add(body.get("folder"))
    if kind == "track_item" and isinstance(body.get("folder"), str) and isinstance(body.get("name"), str):
        add(body["folder"] + "/" + body["name"])
    return out


def post_item():
    """POST /sync/item：一件发件箱任务（JSON 对象，同数据线发件箱里的 task）。效果跟数据线同步就地做这一件一样：
    在笔记库同步锁里调 remote_tasks 里同一批函数（cable_sync._save_one 的那张表）。save 走推送一篇的同一条路（_apply）。"""
    from core import clips, remote_tasks, search_index
    from core.errors import NotRegistered
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "请求体应该是一个 JSON 对象（一件发件箱任务）")
    kind = body.get("type")
    if kind not in ITEM_TYPES:
        raise ApiError(400, "unknown_type", f"type 只能是 {' / '.join(ITEM_TYPES)}")
    checked = [(rel, sandbox.vault_path(rel)) for rel in _item_paths(body)]
    if kind == "save":
        if not checked:
            raise ApiError(400, "bad_path", "save 要带 path")
        rel, full = checked[0]
        return _apply("save", dict(body), full, [])
    root = _root()
    shown = next((rel for rel, _ in checked), "")
    kinds: set = set()
    task: dict = {}
    text = ""
    later: list = []
    try:
        with remote_tasks.vault_kinds() as kinds:
            with _vault_lock(root):
                for rel, full in checked:
                    _recheck(rel, full)
                task = remote_tasks.parse_task(body)
                if kind == "purge_images":
                    text = remote_tasks.purge_images(task)
                elif kind == "track_item":
                    # 带的图不在锁里下：记下来交给下图队列（同 save）
                    with remote_tasks.images_later() as later:
                        text = remote_tasks.save_track_item(task)
                elif kind == "episode_item":
                    text = remote_tasks.save_episode_item(task)
    except remote_tasks.TaskError as e:
        return _task_error(e, "item", shown)
    except clips.JournalError:
        return error_response(422, "rejected", "电脑上的修改记录读不了，这次没做")
    except NotRegistered:
        log.error("api/v1 /sync/item：%s 的写法没有登记（apps/summit 没加载）", kind)
        return error_response(503, "item_unavailable", "电脑上没加载存这类内容的模块，请稍后再试",
                              {"Retry-After": "60"})
    finally:
        if kinds:
            search_index.mark_dirty()
        remote_tasks.notify_written(SOURCE, kinds)
    out = {"ok": True, "type": kind, "result": text}
    if shown:
        out["path"] = shown
    key = "folder" if kind in ("track_item", "episode_item") else "path"
    actual = task.get(key)
    if isinstance(actual, str) and actual and actual != body.get(key):
        # 换了位置（别名表、新布局下老版手机的 Spark/<节目>、电脑重定的新节目名）：告诉手机实际写在哪
        out["actual_path"] = actual
    if later:
        out["images_pending"] = _queue_images(root, later)
    if kind == "images":
        # 下图联网、不拿锁：交给推送用的同一个下图队列，整件跑 save_images（查文章在不在、记来源表、下图）
        n = _queue_images(root, [{"task": task}])
        out["images_pending"] = n
        out["result"] = f"图片排进了下载队列 {n} 张：`{task['path']}`" if n else \
            f"下图队列满了，原地址记进了来源表，打开文章时再下：`{task['path']}`"
    return jsonify(out)


post_item.max_body = MAX_ITEM_BYTES


# ---------------------------------------------------------------- 阅读设置（E2）

def get_prefs():
    """GET /sync/prefs：电脑存着的那份阅读设置（各设备里最后改的）。没有时 prefs 是 null、at 是 0。"""
    from core import cable_sync
    got = cable_sync.load_prefs()
    return jsonify(got or {"prefs": None, "at": 0})


def put_prefs():
    """PUT /sync/prefs {"prefs": {...}, "at": 秒}：谁后改用谁的（规则同数据线，cable_sync.keep_prefs）。
    回 kept（这份收下了没有）和收完以后电脑上的那份。不写笔记库，不拿同步锁。"""
    from core import cable_sync

    def no_constant(name):   # NaN、Infinity、-Infinity 不是合法的 JSON 数，不收
        raise ValueError(name)
    try:
        body = json.loads(request.get_data(cache=True) or b"null", parse_constant=no_constant)
    except ValueError:
        body = None
    at = body.get("at") if isinstance(body, dict) else None
    if not isinstance(body, dict) or not isinstance(body.get("prefs"), dict) \
            or isinstance(at, bool) or not isinstance(at, (int, float)):
        raise ApiError(400, "bad_request", '请求体应该是 {"prefs": {...}, "at": 秒}')
    if len(json.dumps(body)) > cable_sync.PREFS_MAX_CHARS:
        raise ApiError(400, "bad_request", f"阅读设置太长（超过 {cable_sync.PREFS_MAX_CHARS} 字）")
    kept = cable_sync.keep_prefs({"prefs": body["prefs"], "at": at})
    return jsonify({"ok": True, "kept": kept, **(cable_sync.load_prefs() or {"prefs": None, "at": 0})})


def register(app) -> None:
    """把同步接口挂到 create_app 做出的应用上（本机入口、设备入口都挂）。"""
    app.add_url_rule("/sync/tree", "sync_tree", tree, methods=["GET"])
    app.add_url_rule("/sync/file", "sync_get_file", get_file, methods=["GET"])
    app.add_url_rule("/sync/file", "sync_put_file", put_file, methods=["PUT"])
    app.add_url_rule("/sync/file", "sync_delete_file", delete_file, methods=["DELETE"])
    app.add_url_rule("/sync/files", "sync_get_files", get_files, methods=["POST"])
    app.add_url_rule("/sync/attachment", "sync_attachment", post_attachment, methods=["POST"])
    app.add_url_rule("/sync/readlog", "sync_get_readlog", get_readlog, methods=["GET"])
    app.add_url_rule("/sync/readlog", "sync_post_readlog", post_readlog, methods=["POST"])
    app.add_url_rule("/sync/item", "sync_item", post_item, methods=["POST"])          # E2
    app.add_url_rule("/sync/prefs", "sync_get_prefs", get_prefs, methods=["GET"])     # E2
    app.add_url_rule("/sync/prefs", "sync_put_prefs", put_prefs, methods=["PUT"])     # E2
