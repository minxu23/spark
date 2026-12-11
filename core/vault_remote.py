"""手机交来的保险箱动作（docs/方案-保险箱.md §11.8）：/api/v1/tasks 的 vault_put、vault_take、vault_init、vault_rekey。

只走手机直连电脑这一条（POST /api/v1/tasks）。这四种不进 GitHub Issue（core/remote_tasks.parse_task 不认）、
不进数据线发件箱和 /api/v1/sync/item（core/api_v1/sync.ITEM_TYPES 不收）：vault_take 带着解密后的明文，
不能经过 GitHub 或发件箱。直连时请求里的明文只在手机和电脑之间的 TLS 里走。

电脑不解密也不需要密码：
- vault_put {op_id, file_id, rel, blob, hashes}：blob 是手机加好的密文（base64）。电脑核对 blob 的格式，再拿
  hashes 跟电脑上这篇现在的样子逐项比（文章、每个附件、处理记录那一行、标签、摘录）；全对才写 <file_id>.spark-enc，
  再照电脑端「放进」同一套（vault_safe._commit、_forget：处理记录、摘录、原文、附件，任一步失败整个撤回）删原文和附属数据。
  对不上拒收：电脑上的这篇比手机上的新，同步后再放。
- vault_take {op_id, file_id, item}：item 是手机解密后的包（方案 §3.4）。核对格式、路径、files[].sha256，照
  vault_safe._restore_item 写回，最后电脑上的密文移进废纸篓（电脑上没有就算了，记一条警告）。
- vault_init {op_id, vault_json}：电脑上没有 .vault.json 才写，有就拒收。
- vault_rekey {op_id, old_sha256, vault_json}：电脑上现有 .vault.json 的 sha256 跟 old_sha256 一样才换。

vault_json 可以是对象，也可以是 .vault.json 的原文（字符串）。给字符串时电脑逐字节写这段文字，两边的 sha256 一直一样；
给对象时电脑按 vault_box 的写法重新排版，结果里的 sha256 是电脑写出的文件的。电脑只查结构（版本、算法、迭代次数范围、
各字段长度），不知道密码，也就查不了「这把密钥包的是不是原来那把数据密钥」。

同一个 op_id 只执行一次：成功的记在设置目录的 vault-remote-ops.json（留最近 KEEP 条），再交来原样回上次的结果
（duplicate: true）。被拒收的不记，改好以后用同一个 op_id 还能再交。内容不对 PlanError（接口回 400，手机别再交）；
写文件出错 StoreFailed（接口回 503，手机稍后再交）。
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import threading
import time
from typing import Optional

from core import clips, layout, tag_chats, vault

OPS_NAME = "vault-remote-ops.json"
KEEP = 2000
TYPES = ("vault_put", "vault_take", "vault_init", "vault_rekey")

# 请求体上限是 core/api_v1/app.MAX_CONTENT_LENGTH（51 MB）。密文 base64 后约 4/3 倍，留出别的字段的余地：
# 手机直接交的一篇密文最大 36 MB：跟电脑端放进用同一个上限（vault_safe.MAX_PACKAGE_BYTES），加上 SPKENC1 头、nonce、标签的 35 字节
MAX_BLOB_BYTES = 36 * 1024 * 1024 + 35
MAX_FILES = 500
MAX_REL = 400

_FILE_ID_RE = re.compile(r"[0-9a-f]{16}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
HASH_KEYS = {"article", "attachments", "feed_row", "tags", "excerpts"}

NEWER_MESSAGE = "电脑上的这篇比手机上的新，同步后再放"
ATTACH_MESSAGE = "手机上这篇的图片不全，同步后再放"
VAULT_DIFF_MESSAGE = "手机和电脑的保险箱不是同一个，同步后再放"
TAKE_STALE_MESSAGE = "电脑上的这篇已经更新过，同步后再取出"

_LOCK = threading.RLock()


class PlanError(ValueError):
    """交来的内容不对：不要再交。"""


class StoreFailed(RuntimeError):
    """写文件出错：稍后再交。"""


# ---------------------------------------------------------------- op 记录

def ops_path() -> str:
    return os.path.join(tag_chats.settings_dir(), OPS_NAME)


def _ops(data: dict) -> list[dict]:
    raw = data.get("ops")
    return [o for o in raw if isinstance(o, dict) and isinstance(o.get("op_id"), str)] if isinstance(raw, list) else []


def get_record(op_id: str) -> Optional[dict]:
    try:
        data = tag_chats.read_store(ops_path())[0] or {}
    except OSError:
        data = {}
    return next((o for o in reversed(_ops(data)) if o["op_id"] == op_id), None)


def _put_record(rec: dict) -> bool:
    """记下一次成功的执行。写不进去返回 False：动作已经做了，不能因为记录写不进去让手机再交一遍。"""
    def change(data):
        data["ops"] = ([o for o in _ops(data) if o["op_id"] != rec["op_id"]] + [rec])[-KEEP:]
    try:
        tag_chats.update_store(ops_path(), change)
        return True
    except (tag_chats.StoreError, OSError):
        return False


def check_op_id(op_id) -> str:
    from core import organize_rules
    if not isinstance(op_id, str) or not organize_rules.RULE_ID_RE.fullmatch(op_id):
        raise PlanError("op_id 要是 12 位十六进制（小写）")
    return op_id


# ---------------------------------------------------------------- 参数核对

def _file_id(value) -> str:
    if not isinstance(value, str) or not _FILE_ID_RE.fullmatch(value):
        raise PlanError("file_id 要是 16 位十六进制（小写）")
    return value


def _clean_rel(rel, what: str = "rel") -> str:
    """相对笔记库的路径：不带 ..、空段、反斜杠，不指向保险箱自己。"""
    if not isinstance(rel, str) or not rel or len(rel) > MAX_REL or "\\" in rel or "\x00" in rel:
        raise PlanError(f"{what} 不是合规的相对路径")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise PlanError(f"{what} 不是合规的相对路径")
    if layout.is_vault_path(rel):
        raise PlanError("保险箱里的文件不能再放进保险箱")
    return rel


def _article_rel(rel, what: str = "rel") -> str:
    from core import vault_safe
    rel = _clean_rel(rel, what)
    if not rel.endswith(".md") or not vault_safe.kind_of(rel):
        raise PlanError("只有剪藏、论文、信息订阅里的文章能放进保险箱")
    return rel


def _blob(value) -> bytes:
    from core import vault_box
    if not isinstance(value, str) or not value:
        raise PlanError("blob 要是密文的 base64")
    if len(value) > MAX_BLOB_BYTES * 4 // 3 + 16:
        raise PlanError(f"这篇密文超过 36 MB，不能直接交给电脑，在电脑上放进保险箱")
    try:
        data = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        raise PlanError("blob 不是合法的 base64") from None
    if len(data) > MAX_BLOB_BYTES:
        raise PlanError(f"这篇密文超过 36 MB，不能直接交给电脑，在电脑上放进保险箱")
    if len(data) < len(vault_box.MAGIC) + vault_box.NONCE_LEN + vault_box.TAG_LEN + 1 or not data.startswith(vault_box.MAGIC):
        raise PlanError("blob 不是保险箱的密文格式（SPKENC1）")
    return data


def _canon_sha(value) -> str:
    """JSON 值的指纹：键排序、无空格、ensure_ascii=False 的 UTF-8 的 SHA-256（十六进制小写）。"""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()


def _hashes(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) != HASH_KEYS:
        raise PlanError("hashes 要带 article、attachments、feed_row、tags、excerpts 五项（没有的写 null）")
    if not isinstance(raw["article"], str) or not _SHA_RE.fullmatch(raw["article"]):
        raise PlanError("hashes.article 要是 64 位十六进制")
    att = raw["attachments"]
    if not isinstance(att, dict) or len(att) > MAX_FILES or not all(
            isinstance(k, str) and isinstance(v, str) and _SHA_RE.fullmatch(v) for k, v in att.items()):
        raise PlanError("hashes.attachments 要是 {路径: sha256}")
    for k in ("feed_row", "tags", "excerpts"):
        if raw[k] is not None and not (isinstance(raw[k], str) and _SHA_RE.fullmatch(raw[k])):
            raise PlanError(f"hashes.{k} 要是 64 位十六进制或 null")
    return raw


def _current_hashes(g: dict) -> dict:
    """电脑上这篇现在的样子（vault_safe._gather 读到的）的指纹，字段同 hashes。"""
    return {"article": hashlib.sha256(g["data"]).hexdigest(),
            "attachments": {f["path"]: f["sha256"] for f in g["files"][1:]},
            "feed_row": _canon_sha(g["feed_row"]) if g["feed_row"] else None,
            "tags": _canon_sha(g["tag_doc"]) if g["tag_doc"] is not None else None,
            "excerpts": _canon_sha(g["excerpts"]) if g["excerpts"] else None}


# ---------------------------------------------------------------- vault_put

def put(root: str, params: dict) -> dict:
    from core import manifest as core_manifest, vault_box, vault_safe
    _file_id(params.get("file_id"))
    file_id = params["file_id"]
    rel = _article_rel(params.get("rel"))
    blob = _blob(params.get("blob"))
    want = _hashes(params.get("hashes"))
    vault_sha = params.get("vault_sha256")
    if not isinstance(vault_sha, str) or not _SHA_RE.fullmatch(vault_sha):
        raise PlanError("vault_sha256 要是 64 位十六进制")
    if not vault_box.exists(root):
        raise vault_safe.VaultUserError("还没有建保险箱", status=404)
    try:
        header = vault_box.header_path(root).read_bytes()
    except OSError as e:
        raise vault_safe.write_error(e) from None
    if hashlib.sha256(header).hexdigest() != vault_sha:   # 手机用的不是这个保险箱：什么都不动（原文更不会删）
        raise PlanError(VAULT_DIFF_MESSAGE)
    enc_path = vault_box.article_path(root, file_id)
    have_enc = enc_path.is_file()
    if have_enc and enc_path.read_bytes() != blob:
        raise PlanError("保险箱里这个 id 已经有另一篇了")
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root:
        raise PlanError("电脑上找不到这篇文章，同步后再放")
    present = os.path.isfile(full) and os.path.relpath(full, root).replace(os.sep, "/") == rel
    if not present and not have_enc:
        raise PlanError("电脑上找不到这篇文章，同步后再放")
    lock = core_manifest.manifest_lock(os.path.dirname(full)) if clips.is_feed_article(rel) \
        else contextlib.nullcontext()
    warnings: list[str] = []
    with clips.DOC_LOCK, lock:
        if not present:
            # 密文已经在、原文已经不在：上次做了一半或回包没送到，补做收尾（幂等）
            vault_safe._finish_put(root, rel, want, warnings)
            return {"status": "applied", "file_id": file_id, "warnings": warnings}
        g = vault_safe._gather(root, rel, full)
        if g.get("remark"):
            # 手机的包里没有这篇的旁路备注（records.remark），放进去会让明文备注留在 .remarks.json，取出时又带不回。
            # 临时办法：不动旁路，不丢备注，请用户在电脑上放。完整办法：Swift 打包加 records.remark，留待后续。
            raise PlanError("这篇有备注，先在电脑上放进保险箱，或先清除备注")
        cur = _current_hashes(g)
        if set(cur["attachments"]) != set(want["attachments"]):   # 集合要完全相等，不只比交集
            raise PlanError(ATTACH_MESSAGE)
        if cur != want:
            raise PlanError(NEWER_MESSAGE)
        if not have_enc:
            try:
                os.makedirs(os.path.dirname(enc_path), exist_ok=True)
                vault_box._atomic_create(enc_path, blob)
            except FileExistsError:
                raise PlanError("保险箱里这个 id 已经有另一篇了") from None
            except OSError as e:
                raise vault_safe.write_error(e) from None
        vault_safe._commit(root, rel, full, str(enc_path), g, warnings)
        vault_safe._forget(root, rel, g, warnings)
    return {"status": "applied", "file_id": file_id, "warnings": warnings}


# ---------------------------------------------------------------- vault_take

def _check_take_item(item, file_id: str) -> dict:
    """手机交来的解密后的包：格式、路径、sha256、records 的类型都查一遍（它不是电脑自己解出来的，不信）。"""
    from core import vault_safe
    try:
        item = vault_safe.check_item(item)
    except vault_safe.VaultUserError as e:
        raise PlanError(e.message) from None
    rel = _article_rel(item.get("path"), "item.path")
    if item.get("kind") != vault_safe.kind_of(rel):
        raise PlanError("item.kind 跟路径对不上")
    files = item["files"]
    if len(files) > MAX_FILES:
        raise PlanError("item.files 太多")
    folder = clips.article_folder(rel)
    for i, f in enumerate(files):
        sha = f.get("sha256")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise PlanError("item.files 每一项都要带 sha256")
        if i == 0:
            if f["path"] != rel or f.get("role") != "article":
                raise PlanError("item.files 第一项要是文章本身")
        else:
            name = f["path"].rsplit("/", 1)[-1]
            if f["path"] != f"{folder}/attachments/{name}" or not name or name.startswith(".") \
                    or f.get("role") not in ("image", "pdf"):
                raise PlanError("item.files 里有不合规的附件路径")
            _clean_rel(f["path"], "附件路径")
        try:
            vault_safe.file_bytes(f)   # base64 合法、sha256 对得上
        except vault_safe.VaultUserError:
            raise PlanError("item.files 的内容跟 sha256 对不上") from None
        except (binascii.Error, ValueError, UnicodeEncodeError):
            raise PlanError("item.files 的 data 不是合法的 base64") from None
    rec = item.get("records")
    if rec is not None:
        if not isinstance(rec, dict):
            raise PlanError("item.records 要是对象")
        fr = rec.get("feed_row")
        if fr is not None and not (isinstance(fr, dict) and isinstance(fr.get("id"), str)
                                   and isinstance(fr.get("row"), dict)):
            raise PlanError("item.records.feed_row 要是 {id, row} 或 null")
        if rec.get("tags") is not None and not isinstance(rec["tags"], list):
            raise PlanError("item.records.tags 要是列表或 null")
        ex = rec.get("excerpts")
        if ex is not None and not (isinstance(ex, list) and all(isinstance(e, str) for e in ex)):
            raise PlanError("item.records.excerpts 要是字符串列表")
    else:
        item = dict(item, records={})
    return item


def take(root: str, params: dict) -> dict:
    from core import vault_box, vault_safe
    file_id = _file_id(params.get("file_id"))
    enc_sha = params.get("enc_sha256")
    if not isinstance(enc_sha, str) or not _SHA_RE.fullmatch(enc_sha):
        raise PlanError("enc_sha256 要是 64 位十六进制（手机取出的那份密文的 SHA-256）")
    item = _check_take_item(params.get("item"), file_id)
    with clips.DOC_LOCK:
        enc = str(vault_box.article_path(root, file_id))
        if os.path.isfile(enc):   # 电脑上的密文跟手机解的不是同一份（手机取出之后电脑上又改过）：不写回
            with open(enc, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() != enc_sha:
                    raise PlanError(TAKE_STALE_MESSAGE)
        # 上次写回成功、记录没记上，手机又交来：原路径上已经是同样的字节就按成功算，不再写一份「 2」
        here = os.path.join(root, *item["path"].split("/"))
        if os.path.isfile(here) and not os.path.exists(str(vault_box.article_path(root, file_id))):
            with open(here, "rb") as f:
                if f.read() == vault_safe.article_bytes(item):
                    return {"status": "noop", "file_id": file_id, "path": item["path"], "warnings": []}
        out = vault_safe._restore_item(root, item, file_id)
    return {"status": "applied", "file_id": file_id, "path": out["path"], "warnings": out["warnings"]}


# ---------------------------------------------------------------- vault_init、vault_rekey

def _header(raw) -> tuple[dict, Optional[bytes]]:
    """vault_json → (头, 要逐字节写的原文或 None)。只查结构，不需要密码。"""
    from core import vault_box, vault_safe
    exact: Optional[bytes] = None
    if isinstance(raw, str):
        if len(raw) > 64 * 1024:
            raise PlanError("vault_json 太大")
        try:
            header = json.loads(raw)
        except ValueError:
            raise PlanError("vault_json 不是合法的 JSON") from None
        exact = raw.encode("utf-8")
    else:
        header = raw
    if not isinstance(header, dict):
        raise PlanError("vault_json 要是 .vault.json 的内容（对象或原文）")
    weak = vault_safe.TEST_KDF_ITERATIONS is not None and vault_safe.TEST_KDF_ITERATIONS < vault_box.MIN_ITERATIONS
    try:
        if header.get("version") != vault_box.VERSION:
            raise vault_box.VaultCorrupt("版本不认识")
        kdf, wk = header.get("kdf"), header.get("wrapped_key")
        if not isinstance(kdf, dict) or not isinstance(wk, dict) or kdf.get("algorithm") != vault_box.KDF_NAME:
            raise vault_box.VaultCorrupt("缺 kdf 或 wrapped_key，或算法不认识")
        vault_box._check_iterations(kdf.get("iterations"), weak)
        salt = vault_box._b64d(kdf.get("salt"), "kdf.salt")
        nonce = vault_box._b64d(wk.get("nonce"), "wrapped_key.nonce")
        ct = vault_box._b64d(wk.get("ciphertext"), "wrapped_key.ciphertext")
        tag = vault_box._b64d(wk.get("tag"), "wrapped_key.tag")
        if len(salt) != vault_box.SALT_LEN or len(nonce) != vault_box.NONCE_LEN \
                or len(tag) != vault_box.TAG_LEN or len(ct) != vault_box.KEY_LEN:
            raise vault_box.VaultCorrupt("字段长度不对")
    except vault_box.VaultCorrupt as e:
        raise PlanError(f"vault_json 不合规：{e}") from None
    return header, exact


def init(root: str, params: dict) -> dict:
    from core import vault_box, vault_safe
    header, exact = _header(params.get("vault_json"))
    data = exact if exact is not None else vault_box._dump_header(header)
    with vault_safe.SESSION._lock:
        path = vault_box.header_path(root)
        if vault_box.exists(root):
            try:
                same = path.read_bytes() == data
            except OSError:
                same = False
            if same:   # 上次建好了、回包没送到
                return {"status": "noop", "sha256": hashlib.sha256(data).hexdigest()}
            raise PlanError("电脑上已经有保险箱了，不能再建")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            vault_box._atomic_create(path, data)
        except FileExistsError:
            raise PlanError("电脑上已经有保险箱了，不能再建") from None
        except OSError as e:
            raise vault_safe.write_error(e) from None
    return {"status": "applied", "sha256": hashlib.sha256(data).hexdigest()}


def _trash_old_header(path) -> None:
    """替换前把旧 .vault.json 复制进废纸篓（文件名带时间戳）。复制失败抛 503，调用方不替换。"""
    import shutil
    from core import remote_tasks, vault_safe
    try:
        trash = remote_tasks.trash_dir()
        os.makedirs(trash, exist_ok=True)
        stem = f"vault-头 {time.strftime('%Y%m%d-%H%M%S')}"
        dest, n = os.path.join(trash, stem + ".json"), 2
        while os.path.exists(dest):
            dest = os.path.join(trash, f"{stem} {n}.json")
            n += 1
        shutil.copy2(str(path), dest)
    except OSError as e:
        raise vault_safe.VaultUserError(f"旧的保险箱头没能备份进废纸篓（{e.strerror or type(e).__name__}），没有换密码",
                                        status=503) from None


def rekey(root: str, params: dict) -> dict:
    from core import vault_box, vault_safe
    old = params.get("old_sha256")
    if not isinstance(old, str) or not _SHA_RE.fullmatch(old):
        raise PlanError("old_sha256 要是 64 位十六进制")
    header, exact = _header(params.get("vault_json"))
    data = exact if exact is not None else vault_box._dump_header(header)
    with vault_safe.SESSION._lock:
        path = vault_box.header_path(root)
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            raise PlanError("电脑上还没有保险箱") from None
        if current == data:   # 上次换好了、回包没送到
            return {"status": "noop", "sha256": hashlib.sha256(data).hexdigest()}
        if hashlib.sha256(current).hexdigest() != old:
            raise PlanError("电脑上的保险箱头跟手机上的不一样，同步后再改密码")
        _trash_old_header(path)   # 旧头先进废纸篓，复制不成就不替换
        try:
            vault_box._atomic_replace(path, data)
        except OSError as e:
            raise vault_safe.write_error(e) from None
    return {"status": "applied", "sha256": hashlib.sha256(data).hexdigest()}


# ---------------------------------------------------------------- 入口

_RUN = {"vault_put": put, "vault_take": take, "vault_init": init, "vault_rekey": rekey}
_SOURCE = {"vault_put": "vault_put", "vault_take": "vault_take", "vault_init": "vault", "vault_rekey": "vault"}
_TITLE = {"vault_put": "保险箱：放进", "vault_take": "保险箱：取出", "vault_init": "保险箱：建立", "vault_rekey": "保险箱：改密码"}


def run(task_type: str, params: dict, root: str = "") -> dict:
    """执行一件。返回 {op_id, kind, status: applied|noop, ..., duplicate}。"""
    from core import remote_tasks, vault_safe
    if task_type not in _RUN:
        raise PlanError("不认识的任务类型")
    op_id = check_op_id(params.get("op_id"))
    root = vault_safe._real(root)
    with _LOCK:
        prev = get_record(op_id)
        if prev and isinstance(prev.get("result"), dict):
            return dict(prev["result"], duplicate=True)
        try:
            with remote_tasks.vault_kinds() as kinds:
                out = _RUN[task_type](root, params)
        except vault_safe.VaultUserError as e:
            if e.status >= 500:
                raise StoreFailed(e.message) from None
            raise PlanError(e.message) from None
        except OSError as e:
            raise StoreFailed(f"读写文件出错：{e.strerror or type(e).__name__}") from e
        if out.get("status") == "applied":
            kinds = set(kinds)
            if task_type == "vault_put":
                kinds |= {"new"}     # 密文是新文件，原文移走（remove）
            elif task_type == "vault_take":
                kinds |= {"new"}
            else:
                kinds = {"edit"}     # .vault.json
            remote_tasks.notify_written(_SOURCE[task_type], kinds)
        result = {"op_id": op_id, "kind": task_type, **out, "duplicate": False}
        _put_record({"op_id": op_id, "at": time.time(), "kind": task_type, "result": result})
        return result


def submit(task_type: str, params: dict) -> dict:
    """执行一件，登记成已结束的任务（同 organize_remote）。返回 {job_id, result}。内容不对抛 PlanError，写不进去抛 StoreFailed。"""
    from core import organize_remote
    result = run(task_type, params)
    job_id = organize_remote._record_job(task_type, _TITLE[task_type], result)
    return {"job_id": job_id, "result": result}
