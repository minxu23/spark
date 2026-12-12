"""导出：把自己的数据导成一个 Markdown 笔记库压缩包（v0.7 批 7b，docs/云端规格/v0.7-社交与数据主权.md 第四节）。

- 流式生成，不落盘。租约表 export_leases 限制每账号同时一个、全服务同时 GLOBAL_MAX 个；24 小时最多 DAILY_LIMIT 次。
- 流开始前把数据库里要用的内容全部取出（collect），流里不碰数据库连接。
- 压缩包里：私有库的文件（路径不变）、回收区的文件、每篇有笔记的公共文章一个 Markdown、阅读列表、关注、我的推荐、说明。
- 不导出：别人的批注、钥匙、令牌、私人订阅的地址、密码和会话、临时文件和缓存。
"""

from __future__ import annotations

import os
import sqlite3
import stat
import zipfile
from dataclasses import dataclass, field
from typing import Iterator, Optional

from cloud.accounts import ratelimit
from cloud.accounts.common import now as _now
from cloud.db.connection import transaction
from cloud.private import files, trash, vaults
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

GLOBAL_MAX = 2
LEASE_SECONDS = 2 * 3600
DAILY_LIMIT = 3
DAY = 24 * 3600
CHUNK = 1 << 20
STORED_EXT = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".mp3", ".m4a", ".mp4", ".zip", ".mov")


class Running(Exception):
    """这个账号已经有一个导出在跑。"""


class Busy(Exception):
    """全服务同时导出的太多。"""


# ------------------------------------------------------------------ 租约

def acquire(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None) -> int:
    """占一个导出名额和租约，返回租约的 started_at（release 凭它只删自己这一个）。"""
    t = _now(now)
    with transaction(conn):
        conn.execute("DELETE FROM export_leases WHERE expires_at <= ?", (t,))
        if conn.execute("SELECT 1 FROM export_leases WHERE account_id = ?", (account_id,)).fetchone():
            raise Running()
        if conn.execute("SELECT COUNT(*) FROM export_leases").fetchone()[0] >= GLOBAL_MAX:
            raise Busy()
    # 次数：占一次名额（满了抛 RateLimited）。放在租约检查后面：被拒绝的不占次数
    ratelimit.reserve(conn, ratelimit.key("export", "", account_id), t, limit=DAILY_LIMIT, window=DAY)
    with transaction(conn):
        try:
            conn.execute("INSERT INTO export_leases (account_id, started_at, expires_at) VALUES (?, ?, ?)",
                         (account_id, t, t + LEASE_SECONDS))
        except sqlite3.IntegrityError:
            raise Running() from None
    return t


def release(conn: sqlite3.Connection, account_id: str, started_at: int) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM export_leases WHERE account_id = ? AND started_at = ?", (account_id, started_at))


# ------------------------------------------------------------------ 数据库里的内容（流开始前取出）

@dataclass
class Data:
    notes: dict = field(default_factory=dict)        # 公共路径 -> [笔记]
    flags: list = field(default_factory=list)
    follows: list = field(default_factory=list)
    feeds: list = field(default_factory=list)
    recommendations: list = field(default_factory=list)
    clips: list = field(default_factory=list)


def collect(conn: sqlite3.Connection, account_id: str) -> Data:
    d = Data()
    for r in conn.execute("SELECT path, kind, quote, text, visibility, created_at FROM public_notes"
                          " WHERE account_id = ? ORDER BY path, CASE kind WHEN 'reflection' THEN 0 ELSE 1 END,"
                          " COALESCE(start, 0), created_at", (account_id,)):
        d.notes.setdefault(r["path"], []).append(dict(r))
    d.flags = [dict(r) for r in conn.execute("SELECT flag, scope, path, title FROM reading_flags WHERE account_id = ?"
                                             " ORDER BY flag, added_at DESC", (account_id,))]
    d.follows = [dict(r) for r in conn.execute(
        "SELECT c.name AS name, c.kind AS kind FROM follows f JOIN public_catalog c ON c.sub_id = f.sub_id"
        " WHERE f.account_id = ? AND f.unfollowed_at IS NULL ORDER BY c.name", (account_id,))]
    d.feeds = [dict(r) for r in conn.execute("SELECT title, kind FROM private_feeds WHERE account_id = ? ORDER BY title",
                                             (account_id,))]
    d.recommendations = [dict(r) for r in conn.execute(
        "SELECT path, note FROM recommendations WHERE account_id = ? AND withdrawn_at IS NULL ORDER BY first_at DESC",
        (account_id,))]
    d.clips = [dict(r) for r in conn.execute(
        "SELECT title, source FROM square_items WHERE created_by = ? AND status IN ('active', 'hidden')"
        " ORDER BY created_at DESC", (account_id,))]
    return d


# ------------------------------------------------------------------ Markdown 文件

def _title_of(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name[:-3] if name.lower().endswith(".md") else name


def notes_markdown(path: str, rows: list[dict], exported: str) -> str:
    out = [f"# {_title_of(path)}", "", f"> 来自公共库：{path}", f"> 导出于 {exported}", ""]
    reflections = [r for r in rows if r["kind"] == "reflection"]
    if reflections:
        out += ["## 读后感", ""]
        for r in reflections:
            out += [r["text"] + ("（公开中）" if r["visibility"] == "public" else ""), ""]
    marks = [r for r in rows if r["kind"] != "reflection"]
    if marks:
        out += ["## 划线和批注", ""]
        for r in marks:
            out += ["> " + r["quote"].replace("\n", "\n> "), ""]
            if r["kind"] == "note":
                tail = "（公开中）" if r["visibility"] == "public" else ""
                out += ["批注：" + r["text"] + tail, ""]
    return "\n".join(out)


def _list(title: str, lines: list[str], empty: str) -> str:
    return "\n".join([f"# {title}", "", *(lines or [empty]), ""])


def reading_markdown(flags: list[dict]) -> str:
    names = {"starred": "星标", "later": "稍后再读"}
    lines: list[str] = []
    for flag in ("starred", "later"):
        part = [f"- {f['title'] or f['path']}（{'公共' if f['scope'] == 'public' else '私有'}：{f['path']}）"
                for f in flags if f["flag"] == flag]
        if part:
            lines += [f"## {names[flag]}", "", *part, ""]
    return _list("阅读列表", lines, "没有星标和稍后再读。")


def _bullets(items: list[str]) -> list[str]:
    return [f"- {x}" for x in items] or ["- 没有"]


def follows_markdown(follows: list[dict], feeds: list[dict]) -> str:
    kinds = {"podcast": "播客", "track": "跟踪"}
    lines = ["## 关注的公共订阅", "",
             *_bullets([f"{f['name']}（{kinds.get(f['kind'], f['kind'])}）" for f in follows]), "",
             "## 私人订阅", "",
             *_bullets([f"{f['title']}（{kinds.get(f['kind'], f['kind'])}）" for f in feeds]), "",
             "私人订阅的地址和钥匙不导出。"]
    return _list("关注", lines, "")


def recommendations_markdown(recs: list[dict], clips: list[dict]) -> str:
    lines = ["## 推荐过的公共文章", "",
             *_bullets([r["path"] + (f"：{r['note']}" if r["note"] else "") for r in recs]), "",
             "## 放进广场的剪藏", "",
             *_bullets([c["title"] + (f"（{c['source']}）" if c["source"] else "") for c in clips])]
    return _list("我的推荐", lines, "")


# ------------------------------------------------------------------ zip 流

class _Sink:
    """zipfile 往这里写；生成器每写一段就把攒下的字节取走交给响应。没有 tell/seek，zipfile 会按不可回头的流处理。"""

    def __init__(self):
        self.buf = bytearray()

    def write(self, b) -> int:
        self.buf += b
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _safe(name: str) -> bool:
    return bool(name) and not name.startswith("/") and "\\" not in name and "\x00" not in name \
        and ".." not in name.split("/")


def _info(name: str, when: float) -> zipfile.ZipInfo:
    import time
    zi = zipfile.ZipInfo(name, time.gmtime(max(when, 315532800))[:6])
    zi.compress_type = zipfile.ZIP_STORED if name.lower().endswith(STORED_EXT) else zipfile.ZIP_DEFLATED
    zi.external_attr = 0o600 << 16
    return zi


def _trash_entries(pv: vaults.PrivateVault) -> Iterator[tuple[str, int, str]]:
    """回收区里的文件：(压缩包里的名字, 格子目录描述符, 格子里的文件名)。描述符在迭代器往下走之前有效。"""
    try:
        tfd = trash._trash_fd(pv)
    except ApiError:
        return
    try:
        for day, slot, when, slot_fd in trash._walk_slots(tfd):
            info = trash._inspect(slot_fd, day, slot, when)
            for name in sorted(n for n in os.listdir(slot_fd) if not n.startswith(".")):
                path = info.path if info.path and info.name == name else f"{day}/{slot}/{name}"
                yield f"回收区/{path}", slot_fd, name
    finally:
        os.close(tfd)


def _copy_fd(zf: zipfile.ZipFile, sink: _Sink, name: str, fd: int, when: float) -> Iterator[bytes]:
    with zf.open(_info(name, when), "w", force_zip64=True) as w:
        while True:
            chunk = os.read(fd, CHUNK)
            if not chunk:
                break
            w.write(chunk)
            if len(sink.buf) >= CHUNK:
                yield sink.take()


def stream(pv: vaults.PrivateVault, cache: files.AccountCache, data: Data, *, exported: str,
           on_done) -> Iterator[bytes]:
    """压缩包的字节流。on_done() 在结束、出错、客户端断线时都会调用一次（释放租约）。"""
    import time
    sink = _Sink()
    skipped: list[str] = []
    counts = {"files": 0, "trash": 0, "notes": 0}
    try:
        with zipfile.ZipFile(sink, "w") as zf:
            now = time.time()
            try:
                listing = files.list_files(pv, cache)["files"]
            except ApiError:
                listing = []
                skipped.append("私有库的文件清单读不出来")
            for entry in listing:
                rel = entry["path"]
                if not _safe(rel):
                    skipped.append(rel)
                    continue
                try:
                    f, st = files.open_file(pv, rel)
                except ApiError:
                    skipped.append(rel)
                    continue
                with f:
                    yield from _copy_fd(zf, sink, rel, f.fileno(), st.st_mtime)
                counts["files"] += 1
                yield sink.take()
            try:
                for name, slot_fd, fname in _trash_entries(pv):
                    if not _safe(name):
                        skipped.append(name)
                        continue
                    try:
                        fd = os.open(fname, files._READ_FLAGS, dir_fd=slot_fd)
                    except OSError:
                        skipped.append(name)
                        continue
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            skipped.append(name)
                            continue
                        yield from _copy_fd(zf, sink, name, fd, now)
                        counts["trash"] += 1
                    finally:
                        os.close(fd)
                    yield sink.take()
            except ApiError:
                skipped.append("回收区读不出来")
            for path, rows in sorted(data.notes.items()):
                name = f"公共文章笔记/{path}"
                if not _safe(name):
                    continue
                zf.writestr(_info(name, now), notes_markdown(path, rows, exported))
                counts["notes"] += 1
            zf.writestr(_info("阅读列表.md", now), reading_markdown(data.flags))
            zf.writestr(_info("关注.md", now), follows_markdown(data.follows, data.feeds))
            zf.writestr(_info("我的推荐.md", now), recommendations_markdown(data.recommendations, data.clips))
            zf.writestr(_info("说明.txt", now), readme(exported, counts, skipped))
            yield sink.take()
        yield sink.take()
    finally:
        on_done()


def readme(exported: str, counts: dict, skipped: list[str]) -> str:
    lines = [f"Spark 导出，{exported}。", "",
             f"私有库文件 {counts['files']} 个；回收区文件 {counts['trash']} 个；有笔记的公共文章 {counts['notes']} 篇。", "",
             "没有导出的东西：",
             "- 别人的公开批注和读后感（不是你的）。",
             "- 密钥、令牌，私人订阅的地址和钥匙。",
             "- 密码和登录会话。",
             "- 上传和转写的临时文件、缓存。", ""]
    if skipped:
        lines += ["读不出的文件（共 %d 个，不在压缩包里）：" % len(skipped), *[f"- {s}" for s in skipped[:200]], ""]
    return "\n".join(lines)
