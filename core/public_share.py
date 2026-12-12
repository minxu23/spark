"""M8 上行：用户在阅读页逐条公开批注和读后感，逐篇推荐剪藏到广场（规格 v0.8-个人版连接.md 第四节第 4 条）。

规则：
- 每次公开都是用户点按钮；这里没有任何后台自动公开。
- 批注只能挂在已经从公共服务器下载下来的文章上（state["files"]）；划线不走这里（划线只传人数）。
- 本地改了字、删了：显示成「有改动」「已删」，用户点按钮才同步到服务器（改字 PUT，撤回 DELETE）。
- 记录在 public-link.json 的 shared：键 = 文件路径 + 种类 + 划的字 + 前文 + 第几条，值 = {id, text_hash}。
- 广场剪藏只收 Spark/剪藏/ 下自己的剪藏；去掉划线、批注、读后感后走建草稿、传图、发布三步。
"""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata

from core import annotations, clips, vault
from core import public_highlights as hl
from core import public_link as pl
from core.public_client import ClientError

BEFORE_KEEP = 40                # 服务器：前文最多 40 个字（同 core/public_highlights）
MAX_NOTE = 2000                 # 服务器单条批注上限的保守值：超过的先在本地拦住
MAX_CLIP_MD = 2 * 1024 * 1024
MAX_IMAGES, MAX_IMAGE, MAX_TOTAL = 30, 20 * 1024 * 1024, 50 * 1024 * 1024
_IMAGE_REF = re.compile(r"(?<=\]\()attachments/([0-9a-f]{16}\.(?:jpg|png|gif|webp))(?=[)\s])")


def _norm(path: str) -> str:
    p = unicodedata.normalize("NFC", str(path or "").strip().lstrip("/"))
    return p if p.startswith(vault.SPARK_DIRNAME + "/") else f"{vault.SPARK_DIRNAME}/{p}"


def _key(path: str, kind: str, quote: str, before: str, n: int) -> str:
    raw = "\0".join((path, kind, hl.fold(quote), before, str(n)))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def local_notes(path: str, text: str) -> list[dict]:
    """文件里能公开的：挂在划线上的批注，和读后感。[{key, kind, quote, before, text}]"""
    out: list[dict] = []
    defs = annotations.note_defs(text)
    if "[^note-" in text and defs:
        masked = annotations.mask_code(text)
        seen: dict[tuple[str, str], int] = {}
        for m in annotations.MARK_RE.finditer(masked):
            ids = [int(x) for x in re.findall(r"\[\^note-(\d+)\]", m.group(2)) if int(x) in defs]
            if not ids:
                continue
            quote = " ".join(hl.strip(text[m.start(1):m.end(1)]).split())
            if len(hl.fold(quote)) < hl.MIN_LEN or len(quote) > hl.MAX_QUOTE:
                continue
            head = annotations.MARK_RE.sub(lambda mm: mm.group(1), text[:m.start()])
            before = hl.skeleton(head)[-BEFORE_KEEP:]
            for i in ids:
                body = defs[i].strip()
                if not body:
                    continue
                n = seen[(hl.fold(quote), before)] = seen.get((hl.fold(quote), before), -1) + 1
                out.append({"key": _key(path, "note", quote, before, n), "kind": "note", "quote": quote,
                            "before": before, "text": body})
    refl = annotations.reflection(text).strip()
    if refl:
        out.append({"key": _key(path, "reflection", "", "", 0), "kind": "reflection", "quote": "", "before": "", "text": refl})
    return out


def _server_path(st: dict, path: str) -> tuple[str, str] | None:
    """阅读页路径 → (服务器上的路径, 本地文件路径)。不是从公共服务器下载的文件返回 None。"""
    want = _norm(path)
    for server_path, rec in st["files"].items():
        dest = rec.get("dest") or server_path
        if unicodedata.normalize("NFC", dest) == want and server_path.lower().endswith(".md"):
            return server_path, dest
    return None


def _read_local(dest: str) -> str:
    full = pl.safe_target(os.path.realpath(vault.vault_root()), dest)
    if not os.path.isfile(full) or os.path.getsize(full) > 4 * 1024 * 1024:
        raise pl.PathRejected("文件读不了")
    return pl._read_text(full)


def notes_view(path: str) -> tuple[dict, int]:
    """阅读页「公开我的笔记」面板要的：每条笔记的状态。联网不需要，只读本地和状态文件。"""
    cfg = pl.config()
    if cfg is None:
        return {"error": "还没有连接公共服务器"}, 400
    st = pl.load_state(cfg)
    hit = _server_path(st, path)
    if hit is None:
        return {"eligible": False, "reason": "只有从公共服务器下载的文章能公开笔记"}, 200
    server_path, dest = hit
    try:
        items = local_notes(server_path, _read_local(dest))
    except (pl.PathRejected, OSError):
        return {"error": "读不到这篇文章"}, 404
    shared = st["shared"]
    keys = {it["key"] for it in items}
    out = []
    for it in items:
        rec = shared.get(it["key"])
        state = "private" if not rec else ("public" if rec.get("text_hash") == _hash(it["text"]) else "changed")
        out.append({**{k: it[k] for k in ("key", "kind", "quote", "text")}, "state": state})
    removed = [{"key": k, "kind": r.get("kind", "note"), "quote": r.get("quote", ""), "text": r.get("text", "")}
               for k, r in shared.items() if r.get("path") == server_path and k not in keys]
    return {"eligible": True, "path": server_path, "items": out, "removed": removed}, 200


def _find_item(path: str, key: str, st: dict):
    hit = _server_path(st, path)
    if hit is None:
        return None, None
    server_path, dest = hit
    try:
        items = local_notes(server_path, _read_local(dest))
    except (pl.PathRejected, OSError):
        return server_path, None
    return server_path, next((it for it in items if it["key"] == key), None)


def act_note(path: str, key: str, action: str) -> tuple[dict, int]:
    """用户点按钮：publish（公开）、update（更新公开的字）、withdraw（撤回，服务器上删掉）。"""
    if action not in ("publish", "update", "withdraw") or not isinstance(key, str) or not key:
        return {"error": "要写 key 和 action（publish、update、withdraw）"}, 400
    cfg = pl.config()
    if cfg is None:
        return {"error": "还没有连接公共服务器"}, 400
    st = pl.load_state(cfg)
    server_path, item = _find_item(path, key, st)
    if server_path is None:
        return {"error": "只有从公共服务器下载的文章能公开笔记"}, 400
    rec = st["shared"].get(key)

    def work(c):
        if action == "withdraw":
            if not rec:
                return {"ok": True}
            try:
                c.delete_note(rec["id"])
            except pl.ApiError as e:
                if e.status != 404:
                    raise
            return {"ok": True, "gone": True}
        if item is None:
            raise pl.ApiError(404, "not_found", "本地已经没有这条笔记了，只能撤回", 0.0, {})
        if len(item["text"]) > MAX_NOTE:
            raise pl.ApiError(400, "too_long", "这条笔记太长，公开不了", 0.0, {})
        if action == "publish":
            if rec:
                raise pl.ApiError(409, "already_public", "这条已经公开了", 0.0, {})
            made = c.post_note(server_path, item["kind"], quote=item["quote"], before=item["before"], text=item["text"])
            try:
                c.set_note_visibility(made["id"], "public")
            except ClientError:
                try:
                    c.delete_note(made["id"])          # 没公开成：不留私人副本
                except ClientError:
                    pass
                raise
            return {"ok": True, "id": made["id"]}
        if not rec:
            raise pl.ApiError(404, "not_found", "这条还没公开过", 0.0, {})
        c.set_note_visibility(rec["id"], "public", item["text"])
        return {"ok": True, "id": rec["id"]}

    out, code = pl._call_server(work)
    if code == 404 and action == "update" and rec and out.get("code") == "not_found" and item is not None:
        out = {"error": "服务器上已经没有这条了。点「公开」重新公开", "code": "gone_on_server"}
        _forget(cfg, key)
    if code != 200:
        return out, code
    if action == "withdraw":
        _forget(cfg, key)
    else:
        _remember(cfg, key, {"path": server_path, "id": out["id"], "text_hash": _hash(item["text"]),
                             "kind": item["kind"], "quote": item["quote"], "text": item["text"][:200]})
    return notes_view(path)


def _remember(cfg, key: str, rec: dict) -> None:
    with pl._STATE_LOCK:
        st = pl.load_state(cfg)
        st["shared"][key] = rec
        pl._save_state(st, pl._RT["gen"])


def _forget(cfg, key: str) -> None:
    with pl._STATE_LOCK:
        st = pl.load_state(cfg)
        st["shared"].pop(key, None)
        pl._save_state(st, pl._RT["gen"])


# ---------------------------------------------------------------- 广场剪藏

class Refuse(Exception):
    pass


def prepare_clip(path: str) -> tuple[str, str, str, list[str]]:
    """能不能推荐。返回 (规整后的路径, 全路径, 去掉笔记的正文, 图片名)；不能抛 Refuse，话给人看。"""
    rel = _norm(path)
    parts = rel.split("/")
    if len(parts) != 3 or f"{parts[0]}/{parts[1]}" != clips.CLIPS_DIR or not rel.lower().endswith(".md"):
        raise Refuse("只有「剪藏」文件夹里自己存的文章能推荐")
    try:
        full = pl.safe_target(os.path.realpath(vault.vault_root()), rel)
        if not os.path.isfile(full):
            raise Refuse("找不到这篇文章")
        text = pl._read_text(full).replace("\r\n", "\n").replace("\r", "\n")
    except (pl.PathRejected, OSError):
        raise Refuse("读不到这篇文章") from None
    if annotations.is_stub(text):
        raise Refuse("这篇还没抓到正文，不能推荐")
    md = annotations.strip_notes(text)
    if "\0" in md:
        raise Refuse("正文里不能有空字符")
    if not annotations.split_front(md)[1].strip():
        raise Refuse("正文是空的，不能推荐")
    left = annotations.notes_left(md)
    if "raw_line" in left:
        raise Refuse("这篇的代码块里有以「## 读后感」或「[^note-」开头的行，服务器不收")
    if left:
        raise Refuse("先去掉划线和批注再推荐")
    if not _link_of(md):
        raise Refuse("这篇没有原链接，不能推荐")
    if len(md.encode("utf-8")) > MAX_CLIP_MD:
        raise Refuse("正文最多 2 MB，这篇太长了")
    names = list(dict.fromkeys(_IMAGE_REF.findall(md)))
    return rel, full, md, names


def _link_of(md: str) -> str:
    fm = clips.frontmatter(md)
    for k in ("url", "source"):
        v = (fm.get(k) or "").strip()
        if re.match(r"^https?://\S+\Z", v, re.I):
            return v
    return ""


def clip_view(path: str) -> tuple[dict, int]:
    cfg = pl.config()
    if cfg is None:
        return {"error": "还没有连接公共服务器"}, 400
    try:
        rel, _full, _md, names = prepare_clip(path)
    except Refuse as e:
        return {"eligible": False, "reason": str(e)}, 200
    done = pl.load_state(cfg)["clips"].get(rel)
    return {"eligible": True, "images": len(names), "shared": done or None}, 200


def _magic_ok(name: str, d: bytes) -> bool:
    """文件头跟扩展名对得上（同 cloud/api/filetypes.magic_ok；core 不能导入 cloud）。"""
    ext = name[name.rfind("."):].lower()
    if ext == ".png":
        return d.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return d.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return d.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(d) >= 12 and d[:4] == b"RIFF" and d[8:12] == b"WEBP"
    return False


def _load_images(full: str, names: list[str]) -> list[dict]:
    """读正文里引用的图片：[{name, data, sha256, size}]。缺了、太大、文件头不对的直接说。"""
    if len(names) > MAX_IMAGES:
        raise Refuse(f"一篇最多 {MAX_IMAGES} 张图")
    folder = os.path.join(os.path.dirname(full), "attachments")
    out, total = [], 0
    for name in names:
        f = os.path.join(folder, name)
        if os.path.islink(f) or not os.path.isfile(f):
            raise Refuse(f"图片 {name} 在本机找不到，推荐不了")
        size = os.path.getsize(f)
        if size > MAX_IMAGE:
            raise Refuse("有一张图超过 20 MB")
        total += size
        if total > MAX_TOTAL:
            raise Refuse("图片总共超过 50 MB")
        with open(f, "rb") as fh:
            data = fh.read()
        if not _magic_ok(name, data):
            raise Refuse(f"图片 {name} 的格式不对")
        out.append({"name": name, "data": data, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
    return out


def share_clip(path: str) -> tuple[dict, int]:
    """用户点「推荐到广场」：建草稿、传服务器要的图、发布。推荐的是去掉笔记以后的正文。"""
    cfg = pl.config()
    if cfg is None:
        return {"error": "还没有连接公共服务器"}, 400
    try:
        rel, full, md, names = prepare_clip(path)
        images = _load_images(full, names)
    except Refuse as e:
        return {"error": str(e)}, 400

    def work(c):
        draft = c.clip_create(md, "", [{"name": i["name"], "sha256": i["sha256"], "size": i["size"]} for i in images])
        by_name = {i["name"]: i for i in images}
        for name in draft.get("need") or []:
            if name in by_name:
                c.clip_image(draft["id"], name, by_name[name]["data"])
        try:
            return c.clip_publish(draft["id"])
        except pl.ApiError as e:
            if e.status == 409 and e.code == "images_missing":      # 上次中途断了：图全部重传一遍再发布
                for i in images:
                    c.clip_image(draft["id"], i["name"], i["data"])
                return c.clip_publish(draft["id"])
            raise

    out, code = pl._call_server(work)
    if code != 200:
        return out, code
    with pl._STATE_LOCK:
        st = pl.load_state(cfg)
        st["clips"][rel] = {"path": out.get("path") or "", "rec_count": out.get("rec_count")}
        pl._save_state(st, pl._RT["gen"])
    return {"ok": True, "shared": st["clips"][rel]}, 200
