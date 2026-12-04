"""
手机上添加的任务：记在同步仓库（设置里的 sync.github_repo）的 GitHub Issue 里，
电脑上的 Spark 定时（间隔可设）或在设置页手动去看，按现有的接口跑，进度和结果写回 Issue。

为什么用 Issue 不用仓库里的文件：笔记同步（core/github_sync.py）只从本机往上推，
GitHub 上多出本机没有的提交就不推了。手机往仓库里写任务文件会把同步卡住；Issue 不碰仓库内容。

一个任务 = 一个带 spark-task 标签的 Issue，正文里一段

    ```spark-task
    {"type": "link", "url": "https://www.youtube.com/watch?v=…", "dest": {"kind": "show", "folder": "Dwarkesh"}}
    ```

五类任务：
- link：处理一个链接。dest 是放进已有的文件夹（show：老版手机给 Spark/ 下的文件夹名，新版给「播客/Y」「会议/X」）、
  新建节目（new_series）或当成一场会议（summit）。
- check：检查几个订阅（按订阅名或文件夹名）有没有新内容，新的直接处理，每个订阅最多 max_new 条。
- report：笔记洞察按主题自动选材料出报告。
- review：复盘（阅读复盘 / 主题来龙去脉 / 观点检验，见 core/review.py）。
- save：手机上自己生成好的复盘或报告（手机里填了模型 Key 时），存进笔记库 output/ 下（迁移后 Spark/报告/ 下，
  手机交来的新旧写法都按电脑现在的布局换过，见 _to_current_layout）；
  或者手机上存的剪藏（Spark/剪藏/ 下，带图片的原地址，这边下图片、重写索引，见 core/clips.py）。
  或者手机上写的随手记（Spark/笔记/，见 core/jottings.py 和 _save_jotting）。
  只认 output/ 下的 .md；同名文件已经有了、内容一样就算存过，不一样就另存成 _2、_3。

状态用标签表示：没有状态标签 = 等着；「进行中」；「失败」。完成就评论结果并关掉 Issue。
手机上点「重试」= 去掉「失败」标签，下一轮会重新接手。

安全：只接你自己账号开的 Issue（和令牌是同一个账号），只认上面三类任务、http(s) 链接、
Spark/ 下真实存在的文件夹名。令牌按 core/keys 的规矩读（环境变量 SPARK_GITHUB_TOKEN 或
~/.spark/keys/github.key），只放在请求头里，不写进日志、Issue 或设置文件。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import shutil
import sys
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable, Optional

from core import annotations, atomic
from core import clips
from core import doctime
from core import feed_ledger
from core import jottings
from core import keys
from core import layout
from core import settings as core_settings
from core import manifest as core_manifest
from core import output_layout
from core import vault
from core import vault_moves
from core.services import item_save
from core.errors import Busy, TaskError  # noqa: F401  搬到 core/errors.py，这里转出
from core.vault_media import (  # noqa: F401  搬到 core/vault_media.py，这里转出
    BINARY_EXTS, EXTRA_MAX_BYTES, JSON_EXTS, MAX_PURGE_IMAGES, TEXT_EXTS, UTF16_BOMS, NameMatcher, _IMAGE_NAME_RE,
    _raw_forms, _Suffixes, _Unreadable, _image_referenced, blob_sha, doc_paths, file_stamp, is_extra, name_forms,
    read_doc, search_text, vault_docs)
from core import sync_apply
from core.user_agent import SPARK_UA
from core.sync_apply import (  # noqa: F401  搬到 core/sync_apply.py，这里转出
    MAX_SAVE_PATH, REVIEW_DIR, note_conflicts_dir,
    bases as _bases, contained as _contained, deleted_before as _deleted_before, delete_path_ok as _delete_path_ok,
    known as _known, same_version as _same_version, save_path_ok as _save_path_ok, sha as _sha,
)

TASK_LABEL = "spark-task"
RUNNING_LABEL = "进行中"
FAILED_LABEL = "失败"
TOKEN_PROVIDER = "github"
# 定时检查的间隔（分钟）可选这几档，默认 15；设置页切换后台线程最多这么久会注意到
POLL_MINUTES_CHOICES = (5, 15, 30, 60)
DEFAULT_POLL_MINUTES = 15
SETTINGS_RECHECK_SECONDS = 60
JOB_POLL_SECONDS = 5
# 进度评论最多多久改一次，免得一个任务往 Issue 里刷几百次
PROGRESS_EDIT_SECONDS = 30
# 正在跑的任务被别的重任务占着名额（429）时，过多久再试
BUSY_RETRY_SECONDS = 120
MAX_NEW_PER_SUB = 20
DEFAULT_NEW_PER_SUB = 5
MAX_SUBS_PER_TASK = 20
# 手机交来存进笔记库的文件：最多这么多字、路径最多这么长。
# 剪藏的长文、整本书的章节能过 20 万字（2026-11-10《The Commanding Heights》就被挡过），放到 200 万字
MAX_SAVE_CHARS = 2_000_000
MAX_EPISODE_CHARS = 1_500_000      # 手机上写好的一期节目：文字记录能有好几个小时
REPORT_PICK = 15
API = "https://api.github.com"

_BLOCK_RE = re.compile(r"```spark-task[ \t]*\n(.*?)\n```", re.S)
# 进度评论开头的机器可读状态，手机端解析这一行显示进度
STATUS_PREFIX = "<!-- spark-status "

# 跑任务时调的服务函数入口：core/services/direct.DirectServices（每个方法返回 (状态码, 内容)，同走路由时）。
# 测试换成假的时照那些方法名实现。


def _direct_services() -> Any:
    from core.services.direct import DIRECT   # 延迟导入：core/review 导入本模块，direct 又经 review_run 导入 core/review
    return DIRECT


# ---------------------------------------------------------------- 设置与仓库

def mode() -> str:
    """"" = 不接；manual = 只在设置页点「现在检查」时看；auto = 定时看。"""
    m = core_settings.get("sync.remote_tasks") or ""
    return m if m in ("manual", "auto") and repo_slug() else ""


def enabled() -> bool:
    return bool(mode())


def poll_minutes() -> int:
    try:
        n = int(core_settings.get("sync.remote_tasks_minutes") or DEFAULT_POLL_MINUTES)
    except (TypeError, ValueError):
        n = DEFAULT_POLL_MINUTES
    return n if n in POLL_MINUTES_CHOICES else DEFAULT_POLL_MINUTES


def repo_slug() -> str:
    """从同步仓库地址里取 owner/name；不是 GitHub 的地址返回空串。"""
    url = core_settings.get("sync.github_repo") or ""
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com(?::\d+)?/|https://github\.com/)"
                 r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def token() -> str:
    return keys.resolve(TOKEN_PROVIDER)


# ---------------------------------------------------------------- GitHub

class GitHub:
    def __init__(self, slug: str, tok: str, opener=None):
        self.slug = slug
        self._tok = tok
        self._open = opener or urllib.request.urlopen

    def _req(self, method: str, path: str, body: Optional[dict] = None):
        url = API + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self._tok}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": SPARK_UA,
            **({"Content-Type": "application/json"} if data is not None else {}),
        })
        try:
            with self._open(req, timeout=30) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            # 只带状态码和 GitHub 给的说明，不带请求头（里面有令牌）
            try:
                msg = json.loads(e.read() or b"{}").get("message") or ""
            except ValueError:
                msg = ""
            raise TaskError(f"GitHub 返回 {e.code}{'：' + msg if msg else ''}") from None
        except (urllib.error.URLError, OSError) as e:
            raise TaskError(f"连不上 GitHub：{getattr(e, 'reason', e)}") from None
        return json.loads(raw) if raw else None

    def me(self) -> str:
        return (self._req("GET", "/user") or {}).get("login") or ""

    def open_tasks(self) -> list[dict]:
        q = urllib.parse.urlencode({"labels": TASK_LABEL, "state": "open", "per_page": 50,
                                    "sort": "created", "direction": "asc"})
        return [i for i in self._req("GET", f"/repos/{self.slug}/issues?{q}") or []
                if "pull_request" not in i]

    def issues_with_label(self, label: str) -> list[dict]:
        q = urllib.parse.urlencode({"labels": label, "state": "all", "per_page": 20})
        return [i for i in self._req("GET", f"/repos/{self.slug}/issues?{q}") or [] if "pull_request" not in i]

    def comments(self, number: int) -> list[dict]:
        out, page = [], 1
        while True:
            batch = self._req("GET", f"/repos/{self.slug}/issues/{number}/comments?per_page=100&page={page}") or []
            out += batch
            if len(batch) < 100 or page >= 50:
                return out
            page += 1

    def comment(self, number: int, body: str) -> int:
        return (self._req("POST", f"/repos/{self.slug}/issues/{number}/comments", {"body": body}) or {}).get("id", 0)

    def edit_comment(self, comment_id: int, body: str) -> None:
        self._req("PATCH", f"/repos/{self.slug}/issues/comments/{comment_id}", {"body": body})

    def add_label(self, number: int, label: str) -> None:
        self._req("POST", f"/repos/{self.slug}/issues/{number}/labels", {"labels": [label]})

    def remove_label(self, number: int, label: str) -> None:
        try:
            self._req("DELETE", f"/repos/{self.slug}/issues/{number}/labels/{urllib.parse.quote(label)}")
        except TaskError:
            pass   # 本来就没有这个标签

    def close(self, number: int) -> None:
        self._req("PATCH", f"/repos/{self.slug}/issues/{number}", {"state": "closed", "state_reason": "completed"})


# ---------------------------------------------------------------- 解析任务

def _labels(issue: dict) -> set[str]:
    return {(lb.get("name") if isinstance(lb, dict) else str(lb)) for lb in issue.get("labels") or []}


def _moved(rel: str) -> str:
    """别名表（core/vault_moves，笔记库搬家后才有）：旧路径换成新路径；进了废纸篓的前缀抛 gone（不重建）。
    没有别名表时原样返回。"""
    if vault_moves.trashed(rel):
        raise TaskError(f"电脑上这个文件夹已经移进了废纸篓，这次没存：`{rel}`", kind="gone")
    return vault_moves.resolve_moved(rel)


def _spark_ref(ref: str) -> str:
    """手机交来的 Spark/ 下的文件夹写法（「Dwarkesh」「播客/Dwarkesh」，不带「Spark/」）先过别名表，返回相对 Spark/ 的写法。"""
    full = f"{vault.SPARK_DIRNAME}/{ref}"
    moved = vault_moves.resolve_moved(full)
    return ref if moved == full else (layout.spark_rel(moved) or "")


def _show_folder(name: str, *, any_folder: bool = False) -> str:
    """Spark/ 下真实存在的一个节目文件夹，返回绝对路径或空串。认的写法（先过别名表）：
    - 一段名字（老版手机只发名字）：按 core/layout.resolve_show 依次找 播客/、会议/、根目录老位置；
    - 「播客/Y」「会议/X」（新版手机发完整相对路径）。
    any_folder（报告的检索范围）：另外认 Spark/ 下第一层任何真实存在的文件夹（「信息跟进」「信息」「播客」……，
    原来的行为）和 信息/<订阅>。随手记、论文的文件夹都不算。不认 .. 、点开头的段和反斜杠。"""
    if not isinstance(name, str) or not name or name.startswith(".") or "\\" in name:
        return ""
    rel = _spark_ref(name)
    parts = rel.split("/") if rel else []
    if not parts or any(not p or p in (".", "..") or p.startswith(".") for p in parts) \
            or parts[0] in (jottings.DIRNAME, clips.kind_name(clips.PAPERS_DIR)):   # 随手记、论文的文件夹不是节目
        return ""
    spark = vault.spark_dir()
    if any_folder and (len(parts) == 1 or layout.is_track_folder(rel)):
        path = os.path.join(spark, *parts)
        if os.path.isdir(path):
            return path
    found = layout.resolve_show(spark, rel)
    return os.path.join(spark, *found.split("/")) if found else ""


def _rebase(raw: dict) -> dict:
    """任务里笔记库的路径先过别名表（parse_task 一开头调；api_v1、数据线、GitHub 队列三条路都经过 parse_task）。
    改已有文件的（save、images、purge_images）写进废纸篓前缀回 gone；新建内容的（track_item、episode_item）只换前缀。
    返回一份浅拷贝，不改调用方的对象。没有别名表时什么都不换。link 的 dest.folder、report 的 scope 在 _show_folder 里换。"""
    if vault_moves.is_empty(vault_moves.load()):
        return raw
    out = dict(raw)
    kind = out.get("type")
    if kind in ("save", "images", "purge_images", "delete") and isinstance(out.get("path"), str):
        # 删一篇进了废纸篓的：不报错，下面照常走（电脑上已经没有了，算删过）
        out["path"] = vault_moves.resolve_moved(out["path"]) if kind == "delete" else _moved(out["path"])
    if kind in ("track_item", "episode_item") and isinstance(out.get("folder"), str):
        # 新建内容（一篇信息文章、一期节目）只换前缀，不按废纸篓回 gone：废纸篓里的 Spark/a16z/ 跟老版手机按频道名
        # 新建的 Spark/a16z 同名，回 gone 手机会把刚做好的一期扔掉。写到哪由 _parse_track_item、_episode_folder 定
        out["folder"] = vault_moves.resolve_moved(out["folder"])
    if isinstance(out.get("images"), dict):
        out["images"] = {(vault_moves.resolve_moved(k) if isinstance(k, str) else k): v for k, v in out["images"].items()}
    elif kind == "purge_images" and isinstance(out.get("images"), list):
        out["images"] = [vault_moves.resolve_moved(v) if isinstance(v, str) else v for v in out["images"]]
    if kind == "review" and isinstance(out.get("paths"), list):
        out["paths"] = [vault_moves.resolve_moved(v) if isinstance(v, str) else v for v in out["paths"]]
    if kind == "save" and isinstance(out.get("restored_from"), str):
        out["restored_from"] = vault_moves.resolve_moved(out["restored_from"])
    return out


def _to_current_layout(raw: dict) -> dict:
    """报告、复盘、简报的路径换成电脑现在的布局（core/output_layout）：别名表（_rebase）之后调，只兜别名表没写到的。
    没迁移：新版手机交来的 Spark/报告/… 换回 output/…、Spark/信息/简报/…（真库照旧）；
    迁移过：老版手机交来的 output/… 换成 Spark/报告/…。不是这三类的路径不动。返回浅拷贝，不改调用方的对象。"""
    where = {}   # 布局只在真有报告路径时才查（不碰磁盘就不碰）

    def conv(v):
        if not isinstance(v, str) or not output_layout.report_kind(v):
            return v
        if not where:
            root = vault.vault_root()
            where.update(new=output_layout.is_new_layout(root), track=layout.track_dirname(vault.spark_dir(root)))
        return output_layout.to_layout(v, where["new"], where["track"])

    out = dict(raw)
    kind = out.get("type")
    if kind in ("save", "images", "purge_images", "delete") and isinstance(out.get("path"), str):
        out["path"] = conv(out["path"])
    if kind == "save" and isinstance(out.get("restored_from"), str):
        out["restored_from"] = conv(out["restored_from"])
    if kind == "review" and isinstance(out.get("paths"), list):
        out["paths"] = [conv(v) for v in out["paths"]]
    return out


def parse(body: str) -> dict:
    """Issue 正文 → 整理过的任务。不合规就抛 TaskError（原因会写回 Issue）。"""
    m = _BLOCK_RE.search(body or "")
    if not m:
        raise TaskError("正文里没有 ```spark-task 代码块")
    try:
        raw = json.loads(m.group(1))
    except ValueError:
        raise TaskError("spark-task 代码块不是合法的 JSON") from None
    if not isinstance(raw, dict):
        raise TaskError("spark-task 代码块应该是一个对象")
    return parse_task(raw)


def parse_task(raw: dict) -> dict:
    """任务对象 → 整理过的任务（Issue 正文和数据线同步的发件箱共用这一套校验）。"""
    if not isinstance(raw, dict):
        raise TaskError("任务应该是一个对象")
    raw = _rebase(raw)   # 笔记库搬过家（有别名表）：旧路径先换成新路径
    raw = _to_current_layout(raw)   # 报告新旧两种写法：换成电脑现在的布局（output/ 整理，core/output_layout）
    kind = raw.get("type")
    length = raw.get("summary_length") or ""
    if length not in ("", "short", "medium", "long"):
        raise TaskError("summary_length 只能是 short / medium / long")

    if kind == "link":
        url = raw.get("url")
        if not isinstance(url, str) or not re.match(r"^https?://[^\s/]+\S*$", url.strip()) or len(url) > 2000:
            raise TaskError("url 应该是 http:// 或 https:// 开头的链接")
        dest = raw.get("dest") or {"kind": "new_series"}
        if not isinstance(dest, dict) or dest.get("kind") not in ("show", "new_series", "summit"):
            raise TaskError("dest.kind 只能是 show / new_series / summit")
        out = {"type": "link", "url": url.strip(), "dest": {"kind": dest["kind"]}, "summary_length": length}
        if dest["kind"] == "show":
            folder = _show_folder(dest.get("folder"))
            if not folder:
                raise TaskError(f"Spark/ 下没有文件夹「{dest.get('folder')}」")
            out["dest"]["folder"] = folder
        return out

    if kind == "check":
        subs = raw.get("subscriptions")
        if not isinstance(subs, list) or not subs or len(subs) > MAX_SUBS_PER_TASK \
                or not all(isinstance(s, str) and 0 < len(s) <= 200 for s in subs):
            raise TaskError(f"subscriptions 应该是 1 到 {MAX_SUBS_PER_TASK} 个订阅名")
        n = raw.get("max_new", DEFAULT_NEW_PER_SUB)
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_NEW_PER_SUB:
            raise TaskError(f"max_new 应该是 1 到 {MAX_NEW_PER_SUB} 的整数")
        return {"type": "check", "subscriptions": list(dict.fromkeys(subs)), "max_new": n, "summary_length": length}

    if kind == "report":
        topic = raw.get("topic")
        if not isinstance(topic, str) or not topic.strip() or len(topic) > 200:
            raise TaskError("topic 应该是 1 到 200 字的主题")
        scope = raw.get("scope") or ""
        if scope and not _show_folder(scope, any_folder=True):
            raise TaskError(f"Spark/ 下没有文件夹「{scope}」")
        return {"type": "report", "topic": topic.strip(), "scope": scope}

    if kind == "review":
        rk = raw.get("kind")
        if rk not in ("reading", "topic", "claims", "clips", "picked", "tag"):
            raise TaskError("复盘的 kind 只能是 reading / topic / claims / clips / picked / tag")
        out = {"type": "review", "kind": rk}
        if rk == "tag":
            tag = raw.get("tag")
            if not isinstance(tag, str) or not tag.strip() or len(tag) > 200:
                raise TaskError("主题综述的 tag 应该是 1 到 200 字的标签")
            out["tag"] = tag.strip()
        if rk == "picked":
            paths = raw.get("paths")
            if not isinstance(paths, list) or not 2 <= len(paths) <= clips.MAX_PICKED \
                    or not all(isinstance(p, str) and clips.is_note_path(p) for p in paths):
                raise TaskError(f"综合小结的 paths 应该是 2 到 {clips.MAX_PICKED} 篇 Spark/ 或 output/ 下的文章")
            out["paths"] = list(dict.fromkeys(paths))
        topic = raw.get("topic") or ""
        if not isinstance(topic, str) or len(topic) > 200:
            raise TaskError("topic 应该是 200 字以内的主题")
        if rk == "topic" and not topic.strip():
            raise TaskError("主题来龙去脉要填一个主题")
        if topic.strip():
            out["topic"] = topic.strip()
        for key, lo, hi, default in (("days", 1, 366, 7), ("months", 1, 60, 6)):
            v = raw.get(key, default)
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise TaskError(f"{key} 应该是 {lo} 到 {hi} 的整数")
            out[key] = v
        return out

    if kind == "save":
        path, content = raw.get("path"), raw.get("content")
        # 新文件只能存进 output/、剪藏和随手记；Spark/ 下别的地方只收手机做了笔记、整篇发回来的已有文章（带 replace）
        if not isinstance(path, str) or not (_save_path_ok(path) or jottings.is_path(path)
                                             or (raw.get("replace") and _note_path_ok(path))):
            raise TaskError("path 应该是 output/ 下的 .md 文件，或者笔记库 Spark/ 下能做笔记的一篇")
        # 放回原处取消的删除：内容校验之前就记下（这个存本身收不了，取消照样算数，晚到的删除不再执行）
        if raw.get("restore") is True and isinstance(raw.get("cancels"), list) and _delete_path_ok(path):
            _record_cancels(path, raw["cancels"])
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_SAVE_CHARS:
            raise TaskError(f"content 应该是 1 到 {MAX_SAVE_CHARS} 字的正文")
        out = {"type": "save", "path": path, "content": content}
        _parse_edit_fields(raw, out)
        if clips.is_clip_path(path):
            folder = clips.clip_folder(path)   # 剪藏或论文：图片只收这篇所在文件夹的 attachments/ 下的
            images = raw.get("images") or {}
            # 论文还可以带一项 PDF 原件（Spark/论文/attachments/<hash>.pdf → 网址），电脑按网址下；剪藏不收
            if not isinstance(images, dict) or len(images) > clips.MAX_IMAGES \
                    or not all((clips.image_key_ok(k, v) and k.startswith(f"{folder}/attachments/"))
                               or (folder == clips.PAPERS_DIR and clips.pdf_key_ok(k, v)) for k, v in images.items()):
                raise TaskError(f"images 应该是 {folder}/attachments/ 下的图片名 → 原图地址")
            out["images"] = images
            # 可选的「稍后再读」（later: true）：写进笔记库时文件头带上 later: <收到的时刻>（手机自己写了这一行就不动）
            if raw.get("later") is True:
                out["later"] = True
            # 剪藏是手机上那一份说了算（比如后来补写了摘要）：同名的直接覆盖。
            # 手机上改的是电脑同步过来的那篇时带着改之前那一版的指纹：电脑上后来也改过（在 Mac 上划了线）就不覆盖
            out["replace"] = bool(raw.get("replace"))
            base = raw.get("base")
            if out["replace"] and isinstance(base, str) and re.fullmatch(r"[0-9a-f]{64}", base):
                out["base"] = base
            if not out["replace"]:
                out.pop("bases", None)
        elif output_layout.report_kind(path) == "review":   # 复盘目录下（output/复盘/ 或 Spark/报告/复盘/）
            # 手机上改了复盘的标题、写了追问：同名的直接覆盖
            out["replace"] = bool(raw.get("replace"))
        elif jottings.is_path(path):
            # 随手记（Spark/笔记/）：手机上新建的不带 base，写在手机定的那个名字下；改电脑上已有的一条带 bases，
            # 规矩同手机划线发回来的文章（见 save_file → _save_jotting）
            out["replace"] = True
            base = raw.get("base")
            if isinstance(base, str) and re.fullmatch(r"[0-9a-f]{64}", base):
                out["base"] = base
            elif out.get("bases"):
                out["base"] = out["bases"][0]
        elif clips.is_feed_article(path) and raw.get("replace") and (raw.get("new") is True or raw.get("restore") is True) \
                and not out.get("bases") and not (isinstance(raw.get("base"), str) and re.fullmatch(r"[0-9a-f]{64}", raw["base"])):
            # 信息文章当成新的一篇交来、不带 base：手机上换了名字放回原处、手机上生成还没交到电脑就删了又放回、重新交给电脑。
            # 只在电脑上没有这个文件时建；已经有了绝不覆盖（_save_feed_new，同剪藏新文件的规矩）
            out["replace"], out["feed_new"] = True, True
            images = _article_images(raw, path)
            if images:
                out["images"] = images
            # restored_from：换了名字放回时原来的路径（同一个订阅文件夹里），电脑按它找到标着删掉了的那一行
            old = raw.get("restored_from")
            if isinstance(old, str) and old != path and clips.is_feed_article(old) \
                    and clips.article_folder(old) == clips.article_folder(path):
                out["restored_from"] = old
        elif raw.get("replace") or not _save_path_ok(path):
            # 整理稿、会议资料、报告……在手机上划线、批注后整篇发回来：带着改之前那一版的指纹，
            # 电脑上那篇还是那一版才覆盖（电脑可能刚重新生成过），见 save_file
            base = raw.get("base")
            if not isinstance(base, str) and out.get("bases"):
                base = out["bases"][0]
            if not raw.get("replace") or not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{64}", base):
                raise TaskError("改笔记库里已有的文章要带 replace 和 base（改之前那一版的 SHA-256）")
            out["replace"], out["base"] = True, base
            if clips.is_feed_article(path):
                # 信息文章还可以带 images（这篇所在订阅文件夹 attachments/ 下的图片名 → 原图地址）：写好后下图、记进来源表
                images = _article_images(raw, path)
                if images:
                    out["images"] = images
        else:
            out.pop("bases", None)
        return out

    if kind == "purge_images":
        return _parse_purge_images(raw)
    if kind == "images":
        return _parse_images(raw)
    if kind == "cleanup":   # 数据清理（core/cleanup.py）：手机发起扫描、交来人的选择
        from core import cleanup
        return cleanup.parse_task(raw)

    if kind == "track_item":
        return _parse_track_item(raw)

    if kind == "episode_item":
        return _parse_episode_item(raw)

    if kind == "delete":
        path = raw.get("path")
        if not isinstance(path, str) or not _delete_path_ok(path):
            raise TaskError("只能删复盘（output/复盘/ 或 Spark/报告/复盘/）下的 .md、文章（剪藏、论文、信息）和随手记")
        out = {"type": "delete", "path": path}
        _parse_edit_fields(raw, out)
        out.pop("bases", None)
        out.pop("new", None)
        # shas：手机删掉的那几版内容（手机上那份、还没确认的修改、发件箱里撤下的存）。电脑记成墓碑，
        # 删除先到、存后到时，晚到的那份不再建出来
        shas = raw.get("shas")
        if isinstance(shas, list):
            out["shas"] = [h for h in shas if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h)][:64]
        # keys：手机删之前交过的这篇的存（任务里的 key）：它们晚到也不建回来
        keys = raw.get("keys")
        if isinstance(keys, list):
            out["keys"] = [k for k in keys if isinstance(k, str) and clips._KEY_RE.fullmatch(k)][:64]
        out.pop("cancels", None)
        return out

    raise TaskError("type 只能是 link / check / report / review / save / delete / purge_images / images / cleanup / "
                    "track_item / episode_item")


def _article_images(raw: dict, path: str) -> dict:
    """任务里的 images：{<这篇文章所在文件夹>/attachments/<名>: 原图地址}，键只能在这篇自己的文件夹下（clips.image_key_ok_for）。
    没带是空的。"""
    folder = clips.article_folder(path)
    images = raw.get("images") or {}
    if not isinstance(images, dict) or len(images) > clips.MAX_IMAGES \
            or not all(clips.image_key_ok_for(folder, k, v) and isinstance(v, str) and v for k, v in images.items()):
        raise TaskError(f"images 应该是 {folder}/attachments/ 下的图片名 → 原图地址")
    return dict(images)


def _parse_images(raw: dict) -> dict:
    """手机打开文章时下好的图，让电脑也下一份：{"type": "images", "path": 文章, "images": {库内路径: 地址}}。
    不带正文、不改文章；电脑按地址下（clips.download_images），记进来源表。"""
    path = raw.get("path")
    if not isinstance(path, str) or len(path) > MAX_SAVE_PATH or ".." in path.split("/") \
            or any(ord(ch) < 32 for ch in path) or not clips.is_article_path(path):
        raise TaskError("path 应该是一篇文章（剪藏、论文、信息）")
    images = _article_images(raw, path)
    if not images:
        raise TaskError("images 不能是空的")
    return {"type": "images", "path": path, "images": images}


def save_images(task: dict, write_guard: Optional[Callable[[], Any]] = None) -> str:
    """手机交来的图：按地址下进这篇文章文件夹的 attachments/，地址记进来源表。文章文件不动，已经有的图不重下。
    电脑上已经没有这篇（删了）：什么都不做，算完成。
    write_guard：读写笔记库那几步（查文章在不在、记来源表、每张图写盘）拿的锁，联网下图不拿（数据线同步传同步锁）。"""
    guard = write_guard or contextlib.nullcontext
    root = os.path.realpath(vault.vault_root())
    images = task.get("images") or {}
    with guard():
        rel = clips.renamed(root, task["path"])
        if not os.path.isfile(os.path.join(root, *rel.split("/"))):
            return f"电脑上已经没有这篇了，图片没下：`{rel}`"
        for key in images:
            full = os.path.realpath(os.path.join(root, *key.split("/")))
            if os.path.commonpath([full, root]) != root:
                raise TaskError("路径不在笔记库里")
        clips.record_image_sources(root, images)
    got, failed = clips.download_images(images, root, **_guard_kw(write_guard))
    if got:
        _wrote("edit")
    tail = f"（{failed} 张没下成）" if failed else ""
    return f"图片下了 {got} 张：`{task['path']}`{tail}"


def _parse_purge_images(raw: dict) -> dict:
    """手机废纸篓里彻底删除了一篇：它引用的图片（只能是这篇所在文件夹的 attachments/ 下直接的图片文件）。
    哪些真删由电脑自己查（见 purge_images），手机的判断不作数。"""
    path, images = raw.get("path"), raw.get("images")
    if not isinstance(path, str) or not _delete_path_ok(path):
        raise TaskError("path 应该是一篇剪藏、复盘或随手记")
    folder = path.rsplit("/", 1)[0] + "/attachments/"
    if not isinstance(images, list) or len(images) > MAX_PURGE_IMAGES or not all(
            isinstance(i, str) and i.startswith(folder) and _IMAGE_NAME_RE.match(i[len(folder):])
            and ".." not in i.split("/") and not any(ord(ch) < 32 for ch in i) for i in images):
        raise TaskError("images 应该是这篇所在文件夹 attachments/ 下的图片")
    out = {"type": "purge_images", "path": path, "images": list(dict.fromkeys(images))}
    _parse_edit_fields(raw, out)
    out.pop("bases", None)
    return out


# 「笔记库变了」该发哪种 kind（core/vault_events）：存、删、下图的函数本身不发通知，只把实际写了什么记进
# 调用方用 vault_kinds() 打开的集合；调用方（GitHub 任务队列的 Runner、数据线同步、阅读页的删除）按集合发，
# 来源名各用各的。什么都没写（已经是这一版、冲突存了副本、已经没有了）集合是空的，不发。
_VAULT_KINDS: contextvars.ContextVar[Optional[set]] = contextvars.ContextVar("spark_vault_kinds", default=None)


@contextlib.contextmanager
def vault_kinds():
    """在这个 with 里调 save_file / delete_file / save_images / purge_images / save_track_item：
    yield 出来的集合里是实际写进笔记库的 kind（new / edit / remove）。可以嵌套，外层也收得到。"""
    kinds: set = set()
    outer = _VAULT_KINDS.get()
    reset = _VAULT_KINDS.set(kinds)
    try:
        yield kinds
    finally:
        _VAULT_KINDS.reset(reset)
        if outer is not None:
            outer |= kinds


def wrote(kind: str) -> None:
    """记一笔写进笔记库的 kind（没在 vault_kinds() 里时什么都不做）。登记进来的写法（apps/summit/tracking
    的 save_item、save_episode）在真的写了文件的地方调：已经有了、删掉了、等转写这些没写的情况不记。"""
    got = _VAULT_KINDS.get()
    if got is not None:
        got.add(kind)


_wrote = wrote


def _write_doc(full: str, text: str) -> None:
    """写一篇文档：原来没有算 new，有算 edit。"""
    kind = "edit" if os.path.exists(full) else "new"
    atomic.write_text(full, text)
    _wrote(kind)


def notify_written(source: str, kinds) -> None:
    """按 vault_kinds() 收到的发通知。通知发不出去不影响任务。"""
    try:
        from core import vault_events
        vault_events.notify_kinds(source, kinds)
    except Exception:  # noqa: BLE001  同步没排上不影响任务
        pass


def _to_trash(full: str, kind: str = "remove") -> str:
    """移进 macOS 的废纸篓（同名的另起「 2」「 3」，不盖掉废纸篓里已有的）。返回移到哪了。
    kind：记进 vault_kinds() 的那种；移走的是文档用 remove，只是图片用 edit。"""
    trash = trash_dir()
    os.makedirs(trash, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(full))
    dest = os.path.join(trash, stem + ext)
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(trash, f"{stem} {n}{ext}")
        n += 1
    shutil.move(full, dest)
    _wrote(kind)
    atomic._note_search_index(full)   # 全文索引下一次搜索前去掉它
    return dest


def purge_images(task: dict) -> str:
    """手机废纸篓里彻底删除了一篇：它引用的图片，笔记库里别的文档都没提到的，移进 macOS 废纸篓（不直接删）。
    这篇在电脑上还在笔记库里（删除没成功、或者从废纸篓拖了回来）：图片一张不动。
    别的还在废纸篓里的文章（墓碑）记着的图片也不动：那篇还可能放回。"""
    with clips.DOC_LOCK:
        return _purge_images(task)


def _purge_images(task: dict) -> str:
    root = os.path.realpath(vault.vault_root())
    rel = task["path"]
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root:
        raise TaskError("路径不在笔记库里")
    if os.path.exists(full):
        return f"这篇在电脑上还在笔记库里，图片不动：`{rel}`"
    # 修改记录（墓碑在里面）靠不住：别的废纸篓里文章的图分不清，这次一张都不动，任务失败、能重试。
    # 要先查：下面 release_images 一写，坏文件就被挪开、换成空的了
    from core import cleanup
    paused = cleanup.moves_paused(root)
    if paused:
        raise TaskError(f"电脑上的修改记录有问题（{paused}），这次图片一张都没动。"
                        "在电脑的数据清理页确认之后点重试")
    # 手机彻底删除了：这篇墓碑里记着的图片不再算在用（墓碑本身留着，挡晚到的旧任务）
    for r in {rel, clips.renamed(root, rel)}:
        clips.release_images(root, r)
    held = clips.held_images(root)   # 别的还在废纸篓里、可能放回的文章提到的图片：不动
    folder = os.path.realpath(os.path.join(root, *rel.split("/")[:-1], "attachments"))
    targets = {}
    for img in task["images"]:
        p = os.path.realpath(os.path.join(root, *img.split("/")))
        if os.path.dirname(p) != folder or os.path.commonpath([p, root]) != root:
            raise TaskError(f"图片不在这篇的附件文件夹里：`{img}`")
        if os.path.isfile(p):
            targets[os.path.basename(p)] = p
    try:
        used, skipped = _image_referenced(root, set(targets))
    except _Unreadable as e:   # 拿不准就不删：这一轮一张都不动，点重试再查
        raise TaskError(f"笔记库里有文档读不出来（{e}），这次图片一张都没动") from None
    rels = {n: os.path.relpath(p, root).replace(os.sep, "/") for n, p in targets.items()}
    moved = [n for n in sorted(targets) if n not in used and rels[n] not in held]
    for n in moved:
        _to_trash(targets[n], kind="edit")   # 只是图片：同步过去就行，不算删了一篇
    kept = len(targets) - len(moved)
    return f"图片移进了废纸篓 {len(moved)} 张" + (f"，别的文档还在用的 {kept} 张没动" if kept else "") \
        + (f"；这几篇读不了，没查：{'、'.join(skipped[:10])}" if skipped else "")


TRACK_DIR = f"{vault.SPARK_DIRNAME}/{layout.LEGACY_TRACK_DIRNAME}"   # 老名字，只留给老调用方；认目录用 layout.is_track_dir


def _parse_track_item(raw: dict) -> dict:
    """手机上检查订阅写好的一条（见 apps/mobile-ios/Spark/FeedRunner.swift）。
    folder 是 Spark/信息/<订阅> 或老布局的 Spark/信息跟进/<订阅>（core/layout，两个名字都认）；搬过家的旧路径
    parse_task 已经按别名表换过（_rebase）。"""
    folder, name, content = raw.get("folder"), raw.get("name"), raw.get("content")
    entry, summary = raw.get("entry"), raw.get("summary")
    parts = folder.split("/") if isinstance(folder, str) else []
    if not isinstance(folder, str) or len(parts) != 3 or parts[0] != vault.SPARK_DIRNAME \
            or not layout.is_track_dir(parts[1]) or not _save_part_ok(parts[2]) or parts[2] == layout.BRIEF_DIRNAME:
        raise TaskError("folder 应该是 Spark/信息/（老布局 Spark/信息跟进/）下的一个订阅文件夹")
    spark = vault.spark_dir()
    if not os.path.isdir(os.path.join(spark, parts[1])):
        # 写的是库里没有的那个名字（新版手机在老库里写「信息」、或者反过来）：放进库里在用的那个，不另起一个
        old = folder
        parts[1] = layout.track_dirname(spark)
        folder = "/".join(parts)
        if isinstance(raw.get("images"), dict):
            raw = dict(raw, images={(folder + k[len(old):] if isinstance(k, str) and k.startswith(old + "/") else k): v
                                    for k, v in raw["images"].items()})
    if not isinstance(name, str) or not name.endswith(".md") or not _save_part_ok(name):
        raise TaskError("name 应该是订阅文件夹里的一个 .md 文件")
    if not isinstance(content, str) or not content.strip() or len(content) > MAX_SAVE_CHARS:
        raise TaskError(f"content 应该是 1 到 {MAX_SAVE_CHARS} 字的正文")
    if not isinstance(entry, dict) or not isinstance(summary, dict):
        raise TaskError("entry 和 summary 应该是对象")
    eid, date = str(entry.get("id") or ""), str(entry.get("publish_date") or "")
    if not re.fullmatch(r"[0-9a-f]{16}", eid) or (date and not re.fullmatch(r"\d{8}", date)):
        raise TaskError("entry 的 id 或发布日期不对")
    clean = {"id": eid, "title": str(entry.get("title") or "")[:500], "url": str(entry.get("url") or "")[:2000],
             "source_type": "rss"}
    if date:
        clean["publish_date"] = date
    clean.update(_time_fields(entry))
    out = {"type": "track_item", "folder": folder, "name": name, "content": content, "entry": clean,
           "summary": {"tldr": str(summary.get("tldr") or ""), "body": str(summary.get("body") or "")}}
    # 可选的 images（新版手机）：{<订阅文件夹>/attachments/<名>: 地址}，电脑只记进来源表，打开时才下（clips.ensure_images）
    images = _article_images(raw, f"{folder}/{name}")
    if images:
        out["images"] = images
    return out


MAX_BASES = 32   # 同手机 PendingEdits.maxBases：最早的 8 个加最近的


def _parse_edit_fields(raw: dict, out: dict) -> None:
    """手机新版交来的：bases（手机这几次改之前、电脑上可能是的那几版的 SHA-256，第一个跟 base 一样）、
    edited_at（手机上改的时刻，毫秒）。认不出的不要。"""
    bases = raw.get("bases")
    if isinstance(bases, list):
        good = [b for b in bases if isinstance(b, str) and re.fullmatch(r"[0-9a-f]{64}", b)][:MAX_BASES]
        if good:
            out["bases"] = good
    at = raw.get("edited_at")
    if isinstance(at, int) and not isinstance(at, bool) and 631152000000 <= at <= (time.time() + 2 * 86400) * 1000:
        out["edited_at"] = at
    # new：手机上新建的一篇，手机还没看到电脑收下过它（第一份可能根本没到，比如在发件箱里被后来的修改替掉了）。
    # 电脑上没有这个文件时照写（不算「没有了」）；有的话照常比内容（见 _create_new）
    if raw.get("new") is True:
        out["new"] = True
    # restore：用户在手机废纸篓里点了「放回原处」。电脑清掉这篇的墓碑、照常存（墓碑只挡删之前交的旧任务）
    if raw.get("restore") is True:
        out["restore"] = True
    # key：手机给每个存、删任务起的标识。cancels：放回原处时取消的删除任务的 key（迟到的那个删除不再执行）
    if isinstance(raw.get("key"), str) and clips._KEY_RE.fullmatch(raw["key"]):
        out["key"] = raw["key"]
    cancels = raw.get("cancels")
    if isinstance(cancels, list):
        good = [k for k in cancels if isinstance(k, str) and clips._KEY_RE.fullmatch(k)][:16]
        if good:
            out["cancels"] = good


def _applied(task: dict, full: str) -> None:
    """记下写进去的那一版的 blob sha（结果里带回手机：applied_sha）。"""
    try:
        with open(full, "rb") as f:
            task["_applied_sha"] = blob_sha(f.read())
    except OSError:
        pass


def _time_fields(entry: dict) -> dict:
    """手机带来的发表时刻 publish_at、收录时刻 captured_at（ISO 8601 带时差，core/doctime.py）：认得出才留。"""
    out = {}
    for key in ("publish_at", "captured_at"):
        v = entry.get(key)
        if isinstance(v, str) and len(v) <= 40 and isinstance(doctime.parse(v), datetime):
            out[key] = v
    return out


def _episode_folder(folder) -> str:
    """一期节目要写进的节目文件夹（相对笔记库）。认的写法：
    - Spark/播客/<节目>、Spark/会议/<会议>（新版手机）；
    - Spark/<节目>（老版手机、老布局）。新布局下：已有这个节目（播客/、会议/、根目录老位置，core/layout.resolve_show）
      就写进它，没有就放进 播客/<节目>；老布局照旧是 Spark/<节目>。
    要新建节目文件夹时名字按 §2.6 再定一次（subscriptions_store.new_show_name：去掉「 - Videos」，重名加「 Podcast」）：
    手机的书架可能不全，以电脑算的为准。搬过家的旧路径 parse_task 已经按别名表换过。"""
    from core import subscriptions_store
    parts = folder.split("/") if isinstance(folder, str) else []
    ok = len(parts) in (2, 3) and parts[0] == vault.SPARK_DIRNAME and all(_save_part_ok(p) for p in parts[1:]) \
        and parts[-1] not in layout.RESERVED_NAMES and (len(parts) == 2 or parts[1] in layout.CONTAINERS)
    if not ok:
        raise TaskError("folder 应该是 Spark/播客/、Spark/会议/（老布局 Spark/）下的一个节目文件夹")
    spark = vault.spark_dir()
    name = parts[-1]
    if not layout.is_layered(spark):
        # 老布局：照旧写在 Spark/<节目>。带容器的写法也放回这里，不在老库里建出 播客/、会议/
        # （建了 is_layered 就变真，整个库会被当成新布局）
        parent = spark
    elif len(parts) == 2:
        found = layout.resolve_show(spark, name)
        if found:
            return f"{vault.SPARK_DIRNAME}/{found}"
        parent = os.path.join(spark, layout.SERIES_DIR)
    else:
        parent = os.path.join(spark, parts[1])
    final = subscriptions_store.new_show_name(parent, name, "series")
    if not _save_part_ok(final) or final in layout.RESERVED_NAMES:
        raise TaskError("folder 应该是 Spark/ 下的一个节目文件夹")
    if parent != spark:
        found = layout.resolve_show(spark, final)   # 取名对照表沿用的名字可能在另一个容器里（会议/）
        if found:
            return f"{vault.SPARK_DIRNAME}/{found}"
    return vault.SPARK_DIRNAME + "/" + os.path.relpath(os.path.join(parent, final), spark).replace(os.sep, "/")


def _parse_episode_item(raw: dict) -> dict:
    """手机上写好的一期节目（见 apps/mobile-ios/Spark/FeedRunner.swift）：结构化的内容，文件由电脑自己的模板生成。"""
    folder, entry, summary = raw.get("folder"), raw.get("entry"), raw.get("summary")
    folder = _episode_folder(folder)
    # 简讯（频道里的短视频）只有整理稿、没有小结：summary 可以不带，但要带 speech
    short = isinstance(entry, dict) and entry.get("short") is True
    if not isinstance(entry, dict) or not (isinstance(summary, dict) or (short and summary is None)):
        raise TaskError("entry 和 summary 应该是对象")
    eid, date = str(entry.get("id") or ""), str(entry.get("publish_date") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", eid) or not re.fullmatch(r"\d{8}", date):
        raise TaskError("entry 的 id 或播出日期不对")
    source = entry.get("source_type")
    if source not in (None, "substack", "rss") or entry.get("sub_kind") not in (None, "manual", "auto"):
        raise TaskError("entry 的来源不对")
    paragraphs = raw.get("paragraphs")
    if not isinstance(paragraphs, list) or not paragraphs \
            or not all(isinstance(p, list) and len(p) == 2 and isinstance(p[0], (int, float)) and isinstance(p[1], str)
                       for p in paragraphs) or sum(len(p[1]) for p in paragraphs) > MAX_EPISODE_CHARS:
        raise TaskError("paragraphs 应该是 [开始秒数, 文字] 的列表")
    def words(v) -> list:
        return [str(x)[:200] for x in v][:30] if isinstance(v, list) else []
    speech = raw.get("speech")   # 旧版 App 不带这一项
    if speech is not None and not (isinstance(speech, dict) and isinstance(speech.get("text"), str)
                                   and speech["text"].strip() and speech.get("mode") in ("bilingual", "zh", "original")
                                   and len(speech["text"]) <= MAX_EPISODE_CHARS):
        raise TaskError("speech 应该是 {text, mode}")
    if short and summary is None and speech is None:
        raise TaskError("简讯没有小结，要带整理稿")
    # 手机推测的发言人（旧版 App 不带）：每段一个名字，跟 paragraphs 一一对应。格式不对就当没有，不拒收整期
    speakers, speaker_mode = raw.get("speakers"), raw.get("speaker_mode")
    if not (speaker_mode in ("single", "multi") and isinstance(speakers, list) and len(speakers) == len(paragraphs)
            and all(isinstance(x, str) and x.strip() and len(x) <= 200 and "\n" not in x and "\r" not in x for x in speakers)):
        speakers, speaker_mode = None, None
    return {"type": "episode_item", "folder": folder,
            "entry": {"id": eid, "title": str(entry.get("title") or "")[:500], "url": str(entry.get("url") or "")[:2000],
                      "duration": int(entry.get("duration") or 0), "is_raw_session": False, "source_type": source,
                      "publish_date": date, "sub_kind": entry.get("sub_kind")} | ({"short": True} if short else {})
                     | _time_fields(entry) | ({"publish_guessed": True} if entry.get("publish_guessed") is True else {}),
            "summary": None if summary is None else {
                "tldr": str(summary.get("tldr") or ""), "body": str(summary.get("body") or ""),
                "guests": words(summary.get("guests")), "topics": words(summary.get("topics"))},
            "paragraphs": [(float(t), x) for t, x in paragraphs], "lang": str(raw.get("lang") or "")[:20],
            "speech": {"text": speech["text"], "mode": speech["mode"]} if speech else None,
            "speakers": speakers, "speaker_mode": speaker_mode}


def trash_dir() -> str:
    return os.path.expanduser("~/.Trash")


def delete_file(task: dict) -> str:
    """手机上删掉的复盘或剪藏：移进废纸篓（不直接删，想要回来还能从废纸篓拖出来）。已经没有了也算完成。
    剪藏删了要重写索引；文章用过的图片留在 attachments/ 里不动，记进墓碑（数据清理不动它们，见 clips.held_images）。
    task["source"] == "mac"：Mac 应用、网页删的（apps/read 的 /api/delete 传进来）；手机交来的任务经过 parse_task，
    不会带这个字段，一律按手机算。"""
    with clips.DOC_LOCK:
        return _delete_file(task)


def _delete_file(task: dict) -> str:
    root = os.path.realpath(vault.vault_root())
    rel = task["path"]
    if _delete_path_ok(rel):
        rel = clips.renamed(root, rel)   # 剪藏改过名：删的是新名字那篇
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root or not _delete_path_ok(rel):
        raise TaskError("路径不在笔记库的复盘、文章或随手记文件夹里")
    if task.get("key") and task["key"] in clips.cancelled_keys(root, rel):
        return f"这次删除在手机上撤回了（放回原处），没删：`{rel}`"
    tomb = set(task.get("shas") or []) | clips.known_versions(root, rel)
    keys = set(task.get("keys") or []) | clips.seen_keys(root, rel)   # 电脑见过的这篇的存都算进去，不只手机交来的
    if not os.path.isfile(full):
        _record_deleted(root, rel, tomb, keys)
        return f"笔记库里已经没有了：`{rel}`"
    if _bases(task):
        with open(full, "rb") as f:
            current = f.read()
        if not _same_version(root, rel, task, current):
            raise TaskError(f"电脑上这篇在手机删之前又改过，没删：`{rel}`", kind="conflict")
    with open(full, "rb") as f:
        data = f.read()
    tomb.add(_sha(data))
    try:
        from core import cleanup
        images = cleanup.doc_images(root, rel, data)
    except OSError:
        images = []
    if clips.is_feed_article(rel):
        # 信息文章：移进废纸篓和处理记录里标上删掉了，拿着处理记录的锁一起做（批量抓取写文件时也拿这把，见 tracking.process_item）
        folder = os.path.dirname(full)
        with core_manifest.manifest_lock(folder):
            _to_trash(full)
            try:
                feed_ledger.mark_deleted(folder, os.path.basename(full))
            except (OSError, core_manifest.ManifestCorrupt) as e:
                print(f"警告：处理记录没标上删除（{e}），这条以后可能又列进新内容", file=sys.stderr)
    else:
        _to_trash(full)
    _record_deleted(root, rel, tomb, keys, images, "mac" if task.get("source") == "mac" else "phone")
    if clips.is_clip_path(rel):
        clips.rebuild_index(root, clips.clip_folder(rel))
    return f"移进了废纸篓：`{rel}`"


def _record_deleted(root: str, rel: str, shas: set[str], keys: set[str] = frozenset(),
                    images: list[str] = (), source: str = "phone") -> None:
    """记墓碑。记不上（.edits.json 坏了）不算删除失败：文件已经移进了废纸篓，只是晚到的旧任务可能把它建回来。"""
    try:
        clips.record_deleted(root, rel, shas, keys, images, source)
    except clips.JournalError as e:
        print(f"警告：{e}", file=sys.stderr)


def _record_cancels(rel: str, cancels: list) -> None:
    try:
        clips.record_cancelled(os.path.realpath(vault.vault_root()), rel, cancels[:16])
    except clips.JournalError as e:
        print(f"警告：{e}", file=sys.stderr)


def _save_part_ok(part: str) -> bool:
    """路径里的一段：不空、不点开头、没有斜杠和控制字符。"""
    return bool(part) and not part.startswith(".") and part.strip() == part and len(part) <= MAX_SAVE_PATH \
        and "/" not in part and "\\" not in part and not any(ord(ch) < 32 for ch in part)


def save_episode_item(task: dict) -> str:
    """手机上写好的一期节目存进笔记库，记进那个节目的 manifest。
    写法是 apps/summit 登记的「存一期节目」（tracking.save_episode）；没登记抛 NotRegistered。"""
    save_episode = item_save.EPISODE.get()
    root = os.path.realpath(vault.vault_root())
    folder = os.path.realpath(os.path.join(root, *task["folder"].split("/")))
    if os.path.commonpath([folder, root]) != root:
        raise TaskError("路径不在笔记库里")
    text = save_episode(folder, task["entry"], task["summary"], task["paragraphs"], task["lang"],
                        speech=task.get("speech"), speakers=task.get("speakers"),
                        speaker_mode=task.get("speaker_mode"))
    return text   # 写没写、算 new 还是 edit 由 tracking.save_episode 自己记（wrote）


def save_track_item(task: dict) -> str:
    """手机上写好的一条信息跟进存进笔记库，记进那个订阅的 manifest。
    写法是 apps/summit 登记的「存一篇信息文章」（tracking.save_item）；没登记抛 NotRegistered。"""
    save_track_item = item_save.TRACK_ITEM.get()
    root = os.path.realpath(vault.vault_root())
    folder = os.path.realpath(os.path.join(root, *task["folder"].split("/")))
    if os.path.commonpath([folder, root]) != root:
        raise TaskError("路径不在笔记库里")
    images = {k.rsplit("/", 1)[1]: v for k, v in (task.get("images") or {}).items()}   # 来源表里的写法：只要文件名
    text = save_track_item(folder, task["entry"], task["summary"], task["name"], task["content"], images=images)
    if images and text.startswith("存进了笔记库"):
        # 真的写了才下图（2026-12-04 起收的时候就下）。同 save_file：调用方拿着同步锁时（images_later）记下来，
        # 放开锁以后再下；没人要延后就在这里下（_images_after_save：记来源表、联网不拿锁）
        rel = os.path.relpath(folder, root).replace(os.sep, "/")
        pending = {"root": root, "images": {f"{rel}/attachments/{name}": url for name, url in images.items()}}
        later = _DEFER_IMAGES.get()
        if later is not None:
            later.append(pending)
        else:
            text += _images_after_save(pending)
    return text   # 同上：tracking.save_item 真的写了才记 new


def _note_path_ok(path: str) -> bool:
    """手机上做了笔记、整篇发回来的文章：能做笔记的路径（core/annotations.annotatable），字符跟 _save_path_ok 一样严。"""
    return len(path) <= MAX_SAVE_PATH and "\\" not in path and annotations.annotatable(path) \
        and not any(ord(ch) < 32 for ch in path)


def _save_noted(task: dict, root: str) -> str:
    """手机上划线、批注过的一篇：电脑上那篇还是手机改之前那一版（或者已经一样）才覆盖。
    电脑上后来又改过（重新生成、在 Mac 上也划了线）就不覆盖，手机这一版存进 note-conflicts/，不在笔记库里另生一份。
    信息文章带的 images：收下以后（写了、或者已经是这一版）按地址下图、记进来源表；没收下（冲突、没有了）不下。
    图片不在这里下：记在任务上，save_file 放开 DOC_LOCK 以后再下（_images_after_save）。"""
    text = _write_noted(task, root)
    images = task.get("images") or {}
    if images and clips.is_feed_article(task["path"]):
        task["_images_after_save"] = {"root": root, "images": images}
    return text


def _save_feed_new(task: dict, root: str) -> str:
    """信息文章当成新的一篇交来（new / restore，不带 base）：电脑上没有这个文件才建，建好后处理记录里那一行恢复
    （_revive_feed_row）。已经有这个文件：一样、或者改动已经在里面算做过；别的绝不覆盖，手机这一版存进 note-conflicts/、
    任务失败（放回的 conflict，新建的 taken）。带的 images 跟 _save_noted 一样放开锁以后再下"""
    rel = task["path"]
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root:
        raise TaskError("路径不在笔记库里")
    if os.path.exists(full):
        with open(full, "rb") as f:
            current = f.read()
        if current == task["content"].encode("utf-8") or _contained(root, rel, task, current):
            _applied(task, full)
            return f"笔记库里已经是这一版：`{rel}`"
        _keep_phone_version(rel, task["content"], "conflict" if task.get("restore") else "taken")
    text = _create_new(task, root, rel, full)
    text += _revive_feed_row(full, task)
    if task.get("images"):
        task["_images_after_save"] = {"root": root, "images": task["images"]}
    return text


def _revive_feed_row(full: str, task: dict) -> str:
    """新建的信息文章在处理记录里的那一行：已经有指着它的 ok 行就不动；有标着删掉了的那一行（deleted_path 是任务里
    restored_from 的名字，没有就是它自己的名字）就恢复成 ok、relative_path 写现在的名字（同 core/feed_ledger.revive）。
    都没有：不另造一行（处理记录行只由 track_item 建，那里带着条目的 id、网址、发表日期，这里没有），返回一句说明。
    处理记录写不进去不算任务失败（文件已经建好了），返回一句说明"""
    folder, name = os.path.dirname(full), os.path.basename(full)
    old = os.path.basename(task["restored_from"]) if task.get("restored_from") else name
    def fn(manifest: dict) -> str:
        # 短事务里（拿着锁）看文件在不在：不在的话 update(create=False) 不新建
        if not os.path.exists(core_manifest.path(folder)):
            return "（这个订阅没有处理记录，只建了文件）"
        rows = manifest["entries"]
        if any(isinstance(r, dict) and r.get("relative_path") == name and r.get("ok") is True for r in rows.values()):
            return ""
        deleted = {k: r for k, r in rows.items() if isinstance(r, dict) and r.get("deleted") is True}
        eid = next((k for k, r in deleted.items() if r.get("deleted_path") == old), None) \
            or next((k for k, r in deleted.items() if r.get("deleted_path") == name), None)
        if eid is None:
            return "（处理记录里没有这一篇的记录，只建了文件，没另造一条）"
        row = rows[eid]
        for key in ("no_content", "deleted", "deleted_path"):
            row.pop(key, None)
        row.update(ok=True, error=None, relative_path=name, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        return ""

    try:
        return core_manifest.update(folder, fn, ledger=True, create=False)
    except (OSError, core_manifest.ManifestCorrupt) as e:
        print(f"警告：处理记录里没恢复这一条（{e}）", file=sys.stderr)
        return f"（处理记录里没恢复这一条：{e}）"


def _write_noted(task: dict, root: str) -> str:
    rel = task["path"]
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root:
        raise TaskError("路径不在笔记库里")
    if not os.path.isfile(full):
        if task.get("new") or task.get("restore"):   # 手机上新建的、放回原处的：照建
            text = _create_new(task, root, rel, full)
            if task.get("restore") and clips.is_feed_article(rel):
                # 信息文章放回原处：处理记录里标着删掉了的那一行恢复（core/feed_ledger），书架、简报又看得到
                try:
                    feed_ledger.revive(os.path.dirname(full), os.path.basename(full))
                except (OSError, core_manifest.ManifestCorrupt) as e:
                    print(f"警告：处理记录里没恢复这一条（{e}）", file=sys.stderr)
            return text
        raise TaskError(f"电脑上已经没有这篇了：`{rel}`", kind="gone")
    with open(full, "rb") as f:
        current = f.read()
    if current == task["content"].encode("utf-8"):
        _applied(task, full)
        return f"笔记库里已经是这一版：`{rel}`"
    # 先看电脑上是不是手机改之前的某一版（bases、迁移前那版、接回时间行前那份）：是就照写，不管写成什么
    # （手机上撤了划线、改回原样也要写进去）
    if _same_version(root, rel, task, current):
        # 手机那一版还是旧的时间写法：文档头的两行时间、文件头的时间字段用电脑上现在的（core/doctime.carry_time_header）
        written = doctime.carry_time_header(current.decode("utf-8", "replace"), task["content"])
        written = _carry_merged(root, rel, written)
        written = _carry_tags(task, root, rel, written, current)
        _write_doc(full, written)
        # 记下收下的这次：手机下一次改带它本地那份的指纹也认；晚到的祖先认得出已经在里面
        _record_edit(task, root, rel, written, _bases(task) + [_sha(current)])
        _applied(task, full)
        return f"手机上的笔记存进了：`{rel}`" + _journal_note(task)
    # 不是：晚到、重复的旧任务，内容已经在现在这版里（后来一次从它改来的修改已经收下）→ done，applied_sha 是现在这版
    if _contained(root, rel, task, current):
        _applied(task, full)
        return f"笔记库里已经有这一版的改动：`{rel}`"
    _keep_phone_version(rel, task["content"])


def _carry_merged(root: str, rel: str, text: str) -> str:
    """数据清理合并过重复图片：手机交来的（可能是合并前那一版）里指向合并掉的那张的引用换成留下的那张。"""
    from core import cleanup
    return cleanup.carry_merged_images(root, rel, text)


def _carry_tags(task: dict, root: str, rel: str, text: str, current: bytes) -> str:
    """电脑上「和智能体一起整理」改过这篇的标签（core/tag_organize 的标签改写账）：手机交来的是改之前那版，照写会把标签改动冲掉，
    这里把那几次增减接到手机那份的 tags 行上（手机自己改的标签留着）。出任何问题都按原样写，不让存失败。"""
    try:
        from core import tag_organize
        phone = _sha(task["content"].encode("utf-8"))
        return tag_organize.carry_tag_rewrites(root, rel, text, _bases(task) + [phone], current, phone)
    except Exception as e:  # noqa: BLE001  只是接回标签
        print(f"警告：标签整理没接回（{e}）", file=sys.stderr)
        return text


def _record_edit(task: dict, root: str, rel: str, written: str, bases: list[str]) -> None:
    """记下收下的这次修改。文件已经写好了：记录写不进去（.edits.json 坏了）不算任务失败，记在任务上、大声说出来。"""
    try:
        clips.record_edit(root, rel, task["content"], written, bases)
    except clips.JournalError as e:
        task["_journal_problem"] = str(e)
        print(f"警告：{e}", file=sys.stderr)


def _journal_note(task: dict) -> str:
    return f"（修改记录没记上：{task['_journal_problem']}，要处理一下）" if task.get("_journal_problem") else ""


def _create_new(task: dict, root: str, rel: str, full: str) -> str:
    """手机上新建的一篇（new），电脑上还没有：写在手机定的那个名字下，记进修改记录（之后带 bases 的修改认得出）。"""
    os.makedirs(os.path.dirname(full), exist_ok=True)
    written = _carry_merged(root, rel, task["content"])
    _write_doc(full, written)
    _record_edit(task, root, rel, written, _bases(task))
    _applied(task, full)
    return f"手机上新建的存进了笔记库：`{rel}`" + _journal_note(task)


def _keep_phone_version(rel: str, content: str, kind: str = "conflict") -> None:
    """冲突副本（规则在 sync_apply.keep_phone_version）。存到哪儿按这个模块的 note_conflicts_dir 取：测试换的是这个名字。"""
    sync_apply.keep_phone_version(note_conflicts_dir(), rel, content, kind)


def _guard_kw(write_guard) -> dict:
    """下图函数的 write_guard 只在给了时才传：不传时调用跟原来一模一样（测试里换掉的下图函数不认这个参数）。"""
    return {"write_guard": write_guard} if write_guard is not None else {}


_DEFER_IMAGES: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("spark_defer_images", default=None)


@contextlib.contextmanager
def images_later():
    """在这个 with 里调 save_file：带的图不下，待下的（_images_after_save 要的那份）记进 yield 出来的列表，
    save_file 返回的结果里也不带「图片下了几张」。调用方放开自己的锁以后再逐个 _images_after_save，把那句接上。
    数据线同步用：存文档时拿着笔记库同步锁，下图不能拿着它。"""
    later: list[dict] = []
    reset = _DEFER_IMAGES.set(later)
    try:
        yield later
    finally:
        _DEFER_IMAGES.reset(reset)


def save_file(task: dict) -> str:
    """把手机生成好的文件写进笔记库。已经有同名文件：内容一样就不动，不一样另存成 _2、_3……
    写的时候拿着 clips.DOC_LOCK：数据清理移走图片前的最后一查跟它排开。
    图片（剪藏、信息文章带的 images）放开锁以后再下：最坏几十张 × 两个地址 × 20 秒，拿着锁会把别的存、数据清理、
    数据线同步都卡住。文档已经写好、引用了这些图，数据清理看到的是「引用了、文件还没有」，不会移走什么；
    下好的图有文档引用着，算在用。"""
    task.pop("_images_after_save", None)
    ok = False
    try:
        with clips.DOC_LOCK:
            text = _save_file(task)
        ok = True
    finally:
        # 这个临时键一定拿掉：不能跟着任务存进数据线的任务文件
        pending = task.pop("_images_after_save", None)
        if pending and not ok:
            # 文档已经写进去、后面一步（重写索引、记账）出错：任务照样报原来的错，
            # 但原地址记进来源表，以后打开时还能按表补下图
            try:
                clips.record_image_sources(pending["root"], pending["images"])
            except Exception:  # noqa: BLE001  只是记账，不盖掉原来的错
                pass
    if not pending:
        return text
    later = _DEFER_IMAGES.get()
    if later is not None:   # 调用方（数据线同步）放开同步锁以后自己下（images_later）
        later.append(pending)
        return text
    return text + _images_after_save(pending)


def _images_after_save(pending: dict, write_guard: Optional[Callable[[], Any]] = None) -> str:
    """save_file 放开锁以后：原地址记进来源表（图丢了先按表重下），再下图。返回接在结果后面的一句。
    write_guard：记来源表、每张图写盘时拿的锁，联网不拿（数据线同步传笔记库同步锁）；不传不拿。"""
    root, images = pending["root"], pending["images"]
    with (write_guard or contextlib.nullcontext)():
        clips.record_image_sources(root, images)
    got, failed = clips.download_images(images, root, **_guard_kw(write_guard))
    if failed and "signed_url" in pending:   # 小红书的签名地址过期了：重新打开笔记拿新地址补下
        more = clips.refresh_signed_images(images, pending["signed_url"], root, **_guard_kw(write_guard))
        got, failed = got + more, failed - more
    if got:
        _wrote("edit")
    tail = f"，图片下了 {got} 张" if got else ""
    tail += f"（{failed} 张没下成）" if failed else ""
    return tail


def _save_file(task: dict) -> str:
    root = os.path.realpath(vault.vault_root())
    rel = task["path"]
    done = _deleted_before(task, root, clips.renamed(root, rel))
    if task.get("key") and _delete_path_ok(rel):   # 收到过的存记下标识（删这篇时进墓碑）
        try:
            clips.record_seen(root, clips.renamed(root, rel), task["key"])
        except clips.JournalError as e:
            print(f"警告：{e}", file=sys.stderr)
    if done:
        return done
    if jottings.is_path(rel):
        return _save_jotting(task, root)
    if task.get("replace") and clips.is_clip_path(rel):
        return _save_clip(task, root)
    if task.get("feed_new"):
        return _save_feed_new(task, root)
    if task.get("base"):
        return _save_noted(task, root)
    if task.get("replace") and output_layout.report_kind(rel) == "review":
        full = os.path.realpath(os.path.join(root, *rel.split("/")))
        if os.path.commonpath([full, root]) != root:
            raise TaskError("路径不在笔记库里")
        os.makedirs(os.path.dirname(full), exist_ok=True)
        _write_doc(full, task["content"])
        _applied(task, full)
        return f"更新了笔记库里的：`{rel}`"
    stem, ext = os.path.splitext(rel)
    content = _with_later(task, task["content"])
    for i in range(1, 100):
        cand = rel if i == 1 else f"{stem}_{i}{ext}"
        full = os.path.realpath(os.path.join(root, *cand.split("/")))
        if os.path.commonpath([full, root]) != root:
            raise TaskError("路径不在笔记库里")
        if os.path.exists(full):
            try:
                with open(full, encoding="utf-8") as f:
                    if f.read() in (task["content"], content):
                        _applied(task, full)
                        return f"笔记库里已经有了：`{cand}`"
            except OSError:
                pass
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        _write_doc(full, content)
        _applied(task, full)
        return f"存进了笔记库：`{cand}`"
    raise TaskError("同名文件太多了，没存")


def _with_later(task: dict, content: str, full: str = "") -> str:
    """手机交来的新剪藏带 later: true：文件头加上 later: <此刻>（已经有这一行的不动，同 annotations.with_later）。
    电脑上已经有这篇、也在稍后再读里（同一个任务重交）：用那边记的时刻，两次写出来一样。"""
    if not (task.get("later") and clips.is_clip_path(task["path"])):
        return content
    value = ""
    if full and os.path.isfile(full):
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                value = annotations.later_value(f.read(8192))
        except OSError:
            pass
    return annotations.with_later(content, True, value)


def _save_clip(task: dict, root: str) -> str:
    rel = clips.renamed(root, task["path"])   # 剪藏按发表日期改过名：手机上旧名字的修改写进新名字那篇
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root:
        raise TaskError("路径不在笔记库里")
    content = _with_later(task, task["content"], full)
    before: list[str] = []
    current = None
    if os.path.isfile(full):
        with open(full, "rb") as f:
            current = f.read()
        # 旧版手机整篇交来的还是旧的时间写法（- 发布：、- 剪藏：），文件头也没有 clipped_at 这些：
        # 电脑上这篇已经是新写法的，时间行和这几个字段接过来，不被旧版盖回去
        content = doctime.carry_time_header(current.decode("utf-8", "replace"), content)
        # 放回原处、或者手机上新存的（new）、不带 bases，电脑上已经有这个文件：不覆盖。一样、或者已经在里面才算做过；
        # 别的：放回的当冲突，新存的是同名的另一篇（另一台设备同一天剪了同一篇，kind=taken，手机换个名字重交）。
        # 不带 new 的老版手机照旧直接覆盖
        if (task.get("restore") or task.get("new")) and not _bases(task) and current != content.encode("utf-8"):
            if _contained(root, rel, task, current):
                _applied(task, full)
                return f"笔记库里已经有这一版的改动：`{rel}`"
            _keep_phone_version(rel, task["content"], "conflict" if task.get("restore") else "taken")
        # 先看是不是手机改之前的某一版（是就照写，撤了划线也写）；不是再看是不是晚到的、已经包含在里面的旧任务
        if _bases(task) and current != content.encode("utf-8") and not _same_version(root, rel, task, current):
            if _contained(root, rel, task, current):
                _applied(task, full)
                return f"笔记库里已经有这一版的改动：`{rel}`"
            _keep_phone_version(rel, task["content"])
        before = [_sha(current)]
    elif _bases(task) and not task.get("new") and not task.get("restore"):
        # 带着 base 改的一篇（电脑上原来有），电脑上已经没有了（删了、移进了废纸篓）：不把它变回来，手机上那一版留着。
        # 手机上新建的（new）照写：第一份可能根本没到电脑
        raise TaskError(f"电脑上已经没有这篇了（删了或移进了废纸篓），手机上这次修改没存：`{rel}`", kind="gone")
    os.makedirs(os.path.dirname(full), exist_ok=True)
    content = _carry_merged(root, rel, content)
    if current is not None:
        content = _carry_tags(task, root, rel, content, current)
    _write_doc(full, content)
    _record_edit(task, root, rel, content, _bases(task) + before)
    _applied(task, full)
    if task.get("images"):   # 图片放开 DOC_LOCK 以后再下、记进来源表（save_file）；索引不看图片，照旧在锁里重写
        task["_images_after_save"] = {"root": root, "images": task["images"],
                                      "signed_url": clips.frontmatter(task["content"]).get("url") or ""}
    clips.rebuild_index(root, clips.clip_folder(rel))
    return f"{clips.kind_name(clips.clip_folder(rel))}存进了笔记库：`{rel}`" + _journal_note(task)


def _save_jotting(task: dict, root: str) -> str:
    """手机上写的随手记（Spark/笔记/，core/jottings.py）。规矩同别的手机修改：收不收只看内容，不看时间
    （edited_at 只决定先做哪件）。
    - 电脑上没有这个文件：手机上新建的（new，或者不带 bases 的老写法）写在手机定的那个名字下，记进修改记录；
      改已有的一条（带 bases、不是 new）算 gone，不把它变回来；
    - 电脑上有：一模一样 → 做过；电脑上是手机改之前的某一版（bases）→ 写（_save_noted）；手机这份是现在这版的祖先 → 做过；
      别的都不覆盖，手机这一版存进 note-conflicts/：手机上新建的、交来的这份和它的来历电脑都没见过，是同名的另一篇
      （kind=taken，手机换个名字重交）；别的是两边都改过（kind=conflict）。"""
    rel = task["path"]
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root:
        raise TaskError("路径不在笔记库里")
    if not os.path.isfile(full):
        if _bases(task) and not task.get("new") and not task.get("restore"):   # 放回原处的照建
            raise TaskError(f"电脑上已经没有这篇了：`{rel}`", kind="gone")
        return _create_new(task, root, rel, full)
    with open(full, "rb") as f:
        current = f.read()
    if current == task["content"].encode("utf-8"):
        _applied(task, full)
        return f"笔记库里已经是这一版：`{rel}`"
    if _bases(task) and _same_version(root, rel, task, current):
        return _save_noted(task, root)
    if _contained(root, rel, task, current):
        _applied(task, full)
        return f"笔记库里已经有这一版的改动：`{rel}`"
    # 手机上新建的这一篇（不带 bases 的是老写法的新建）；放回原处的不算新建，电脑上已有的是同一篇
    new = (task.get("new") or not _bases(task)) and not task.get("restore")
    _keep_phone_version(rel, task["content"], "taken" if new and not _known(root, rel, task) else "conflict")


# ---------------------------------------------------------------- 状态评论

def status_comment(state: str, text: str, **extra) -> str:
    meta = json.dumps({"state": state, **extra}, ensure_ascii=False)
    return f"{STATUS_PREFIX}{meta} -->\n{text}"


class Progress:
    """一个任务一条进度评论，跑的过程中隔一会儿改一次。"""

    def __init__(self, gh: GitHub, number: int):
        self.gh, self.number = gh, number
        self.comment_id = 0
        self._last = 0.0

    def update(self, text: str, *, force: bool = False, **extra) -> None:
        now = time.time()
        if not force and now - self._last < PROGRESS_EDIT_SECONDS:
            return
        self._last = now
        body = status_comment("running", text, **extra)
        try:
            if self.comment_id:
                self.gh.edit_comment(self.comment_id, body)
            else:
                self.comment_id = self.gh.comment(self.number, body)
        except TaskError:
            pass   # 进度写不上去不影响任务本身


# ---------------------------------------------------------------- 跑任务

_STAGE_TEXT = {"subtitles": "下载字幕", "subtitle": "下载字幕", "transcript": "整理文字记录", "speech": "整理稿",
               "summary": "写小结", "overall": "写总结", "overall_summary": "写总结", "speakers": "识别发言人",
               "digest": "读材料", "compose": "写报告", "skip": "跳过已处理的", "overview": "列出要处理的",
               "paused": "暂停了", "queued": "排队", "rename": "整理文件名", "repair": "检查已有的文件",
               "translate": "翻译"}


def _progress_parts(st: dict) -> tuple[str, str]:
    """这一步在做什么、在做哪一条。取任务日志的最后一行（「[2/18] 下载字幕：标题」「  正在整理演讲稿：标题」），
    没有日志或者那行不是在说某一条（列清单），就用阶段名。"""
    stage = st.get("stage") or ""
    fallback = _STAGE_TEXT.get(stage, "") or "进行中"
    log = st.get("log") if isinstance(st.get("log"), list) else []
    last = next((str(x) for x in reversed(log) if str(x).strip()), "")
    detail = re.sub(r"^\s*\[\d+/\d+\]\s*", "", last).strip()
    if not detail or stage == "overview":
        return fallback, ""
    step, colon, item = detail.partition("：")
    step = re.sub(r"^[^\w（《]+", "", step).strip().removeprefix("正在") or fallback
    return (step[:40], item.strip()[:120]) if colon else (step[:40], "")


def _progress_text(label: str, st: dict) -> str:
    """进度一句话：第几条、在做什么、哪一条。"""
    cur, total = st.get("current") or 0, st.get("total") or 0
    step, item = _progress_parts(st)
    head = f"{label}第 {cur}/{total} 条" if total else label
    return f"{head}：{step}" + (f"：{item if len(item) <= 80 else item[:80] + '…'}" if item else "")


class Runner:
    def __init__(self, services: Any, progress: Progress, sleep=time.sleep):
        # services：core/services/direct.DIRECT（测试里换成假的）。只跑存文件、删文件这类任务时用不到它
        self.services, self.progress, self.sleep = services, progress, sleep
        self.subject = ""      # 进度卡片上的名字：节目或者会议名，比链接好认
        # 检查订阅勾了几个订阅时，整个任务做到第几个（从 1 数）、一共几个。current/total 只算当前这个订阅里的条数，
        # 手机靠这两个把进度条算成整个任务的。别的任务不给（parts 是 0）
        self.part, self.parts = 0, 0

    def _position(self) -> dict:
        return {"part": self.part, "parts": self.parts} if self.parts else {}

    @staticmethod
    def _ok(answer: "tuple[int, Any]") -> Any:
        """服务函数的 (状态码, 内容)：名额满、文件夹被占着抛 Busy，别的不接抛 TaskError（那句话照原样），接了返回内容。"""
        status, data = answer
        if status in (409, 429):   # 重任务名额满了，或者要写的文件夹正被别的任务占着
            raise Busy()
        if status >= 400:
            raise TaskError((data or {}).get("error") if isinstance(data, dict) else f"接口返回 {status}")
        return data

    def _wait(self, poll: "Callable[[], tuple[int, Any]]", label: str) -> dict:
        """轮询一个后台任务直到结束，顺手更新进度评论。poll() 返回进度接口的 (状态码, 内容)。返回最后一次的状态。"""
        while True:
            status, st = poll()
            if status >= 400 or not isinstance(st, dict):
                raise TaskError(f"{label}：查不到任务进度（Spark 可能重启过）")
            if st.get("done"):
                if st.get("error"):
                    raise TaskError(f"{label}：{st['error']}")
                if st.get("ok") is False and not st.get("stopped"):
                    raise TaskError(f"{label}：没有成功")
                if st.get("stopped"):
                    raise TaskError(f"{label}：在电脑上被停止了")
                return st
            cur, total = st.get("current") or 0, st.get("total") or 0
            step, item = _progress_parts(st)
            self.progress.update(_progress_text(label, st), stage=st.get("stage") or "", current=cur, total=total,
                                 step=step, item=item, subject=self.subject, **self._position())
            self.sleep(JOB_POLL_SECONDS)

    def run(self, task: dict) -> str:
        return {"link": self._link, "check": self._check, "report": self._report,
                "review": self._review, "save": self._save, "delete": self._delete,
                "purge_images": self._purge_images, "images": self._images, "cleanup": self._cleanup,
                "track_item": self._track_item, "episode_item": self._track_item}[task["type"]](task)

    # -- 手机打开文章时下好的图：电脑也下一份
    def _images(self, task: dict) -> str:
        with vault_kinds() as kinds:
            text = save_images(task)
        notify_written("remote_images", kinds)
        return text

    # -- 手机废纸篓里彻底删除了一篇：只有它用的图片移进废纸篓
    def _purge_images(self, task: dict) -> str:
        with vault_kinds() as kinds:
            text = purge_images(task)
        notify_written("remote_images", kinds)
        return text

    # -- 手机上的数据清理：扫描、按人的选择清理（电脑自己再查一遍，见 core/cleanup.py）
    def _cleanup(self, task: dict) -> str:
        from core import cleanup
        return cleanup.run_task(task)

    # -- 手机生成好的复盘、报告，存进笔记库
    def _save(self, task: dict) -> str:
        with vault_kinds() as kinds:
            text = save_file(task)
        notify_written("remote_save", kinds)   # 新建发 new，改已有的发 edit，什么都没写不发
        return text

    # -- 手机上写好的一条信息跟进、一期节目
    def _track_item(self, task: dict) -> str:
        with vault_kinds() as kinds:
            text = (save_episode_item if task["type"] == "episode_item" else save_track_item)(task)
        notify_written("remote_track_item", kinds)
        return text

    # -- 手机上删掉的复盘
    def _delete(self, task: dict) -> str:
        with vault_kinds() as kinds:
            text = delete_file(task)
        notify_written("remote_delete", kinds)   # 移进了废纸篓发 remove；已经没有了、撤回了不发
        return text

    # -- 处理一个链接
    def _link(self, task: dict) -> str:
        self.progress.update("读取链接", force=True)
        found = self._ok(self.services.discover({"url": task["url"]}))
        entries = found.get("entries") or []
        if not entries:
            raise TaskError("这个链接里没有找到能处理的内容")
        dest = task["dest"]
        payload: dict = {"entries": entries, "do_summary": True, "do_speech_script": True, "skip_existing": True}
        if task.get("summary_length"):
            payload["summary_length"] = task["summary_length"]
        if dest["kind"] == "show":
            folder = dest["folder"]
            try:   # 原样读：只要是合法 JSON 就取 content_type、source_url，不要求有 entries（core/manifest.load 要求）
                with open(core_manifest.path(folder), encoding="utf-8") as f:
                    manifest = json.load(f)
            except (OSError, ValueError):
                manifest = {}
            # 已有文件夹的来源地址原样留着：process_job 会把 source_url 写进处理记录
            payload.update(summit_title=os.path.basename(folder), output_dir=os.path.dirname(folder), keep_title=True,
                           content_type=manifest.get("content_type") or "series",
                           source_url=manifest.get("source_url") or task["url"])
            where = os.path.basename(folder)
        else:
            title = found.get("summit_title") or "Untitled"
            if title in (jottings.DIRNAME, *(clips.kind_name(d) for d in clips.CLIP_DIRS), *layout.RESERVED_NAMES):
                title += "（节目）"   # 这几个名字是随手记、剪藏、论文、信息、会议/播客这几层自己的文件夹
            content_type = "summit" if dest["kind"] == "summit" else "series"
            # 新节目的名字按 §2.6 定（去掉「 - Videos」，重名时播客加「 Podcast」）；已有同名节目就加进去，名字不动。
            # 放在哪由 run_meeting 按类型取默认目录（新布局 会议/、播客/，老布局 Spark/）
            from core import subscriptions_store
            base = core_settings.output_dir("summit" if content_type == "summit" else "podcast")
            title = subscriptions_store.new_show_name(base, title, content_type)
            payload.update(summit_title=title, source_url=found.get("source_url") or task["url"],
                           content_type=content_type)
            where = title
        self.subject = where
        job_id = self._ok(self.services.run_meeting(payload))["job_id"]
        st = self._wait(lambda: self.services.meeting_status(job_id), "处理")
        res = st.get("result") or {}
        failed = len(res.get("failed_entries") or [])
        waiting = len(res.get("waiting_entries") or [])   # 没有字幕、只排进转写队列的：没有生成内容
        ok = max(len(entries) - failed - waiting, 0)
        out = res.get("output_dir") or ""
        rel = os.path.relpath(out, vault.vault_root()) if out else where
        if waiting and not ok:
            text = f"{waiting} 条没有字幕，已排进转写队列（还没有生成内容）"
        else:
            text = f"处理完 {ok} 条，写进 `{rel}`"
            if waiting:
                text += f"；{waiting} 条没有字幕，已排进转写队列"
        if failed:
            text += f"；{failed} 条没成功，电脑上看任务日志"
        if failed and not ok and not waiting:
            raise TaskError(text)
        return text

    # -- 检查订阅
    def _check(self, task: dict) -> str:
        subs = []
        for kind in ("podcast", "track"):
            status, items = self.services.subscriptions(kind)
            if status < 400 and isinstance(items, list):
                subs += items
        lines, problems = [], []
        self.parts = len(task["subscriptions"])
        for i, name in enumerate(task["subscriptions"], 1):
            self.part = i
            sub = next((s for s in subs if name in (s.get("name"), os.path.basename(s.get("folder") or ""))), None)
            if not sub and "/" not in name:
                # 老版手机按搬家前的文件夹名交来（别名表里「a16z - Videos」→「播客/a16z Podcast」）：按新名字再找一次
                moved = _spark_ref(name).rsplit("/", 1)[-1]
                if moved and moved != name:
                    sub = next((s for s in subs if moved in (s.get("name"), os.path.basename(s.get("folder") or ""))),
                               None)
            if not sub:
                problems.append(f"没有叫「{name}」的订阅")
                continue
            # 换到下一个订阅：上一个订阅的条数、步骤清掉，不然进度条按上一个的第几条算
            self.subject = name
            self.progress.update(f"检查「{name}」", force=True, current=0, total=0, step="", item="",
                                 subject=name, **self._position())
            found = self._ok(self.services.check_subscription(sub["id"], {}))
            if found.get("error"):
                problems.append(f"「{name}」：{found['error']}")
                continue
            new = sorted(found.get("new_entries") or [], key=lambda e: e.get("publish_date") or "", reverse=True)
            ids = [e["id"] for e in new[:task["max_new"]]]
            if not ids:
                lines.append(f"「{name}」没有新内容")
                continue
            extra = {"summary_length": task["summary_length"]} if task.get("summary_length") else {}
            warned = 0
            if sub.get("kind") == "podcast":
                job_id = self._ok(self.services.update_podcast(sub["id"], {"entry_ids": ids, **extra}))["job_id"]
                self.subject = name
                self._wait(lambda: self.services.meeting_status(job_id), f"「{name}」")
            else:
                job_id = self._ok(self.services.track_run(
                    {"selections": [{"sub_id": sub["id"], "entry_ids": ids}], **extra}))["job_id"]
                self.subject = name
                st = self._wait(lambda: self.services.track_status(job_id), f"「{name}」")
                # 外文文章抓取时自动配上译文（tracking.process_item）；有段落没译成的不算失败，提一句
                warned = len(((st or {}).get("result") or {}).get("warnings") or [])
            more = len(new) - len(ids)
            lines.append(f"「{name}」处理了 {len(ids)} 条新内容" + (f"，还有 {more} 条没处理" if more > 0 else "")
                         + (f"，{warned} 篇的译文没译全" if warned else ""))
        if problems and not lines:
            raise TaskError("；".join(problems))
        return "；".join(lines + problems)

    # -- 出报告
    def _report(self, task: dict) -> str:
        self.progress.update("检索笔记", force=True)
        body = {"topic": task["topic"]}
        if task.get("scope"):
            body["folder"] = os.path.relpath(_show_folder(task["scope"], any_folder=True), vault.vault_root())
        result = self._search(body)
        if result.get("need_choice"):
            # 主题有几种含义：手机上没法当场选，按第一种接着检索
            senses = result.get("senses") or []
            if not senses:
                raise TaskError("主题有几种含义，没法自动选")
            result = self._search(dict(body, sense=senses[0]))
        if result.get("insufficient"):
            raise TaskError(result["insufficient"])
        cands = result.get("candidates") or []
        picked = [c["path"] for c in cands if (c.get("relevance") or 0) >= 3][:REPORT_PICK] \
            or [c["path"] for c in cands[:5]]
        if not picked:
            raise TaskError("没有找到相关的笔记")
        job_id = self._ok(self.services.notes_run({"notes": picked, "topic": task["topic"], "focus": task["topic"],
                                                   "source": "topic"}))["job_id"]
        st = self._wait(lambda: self.services.notes_progress(job_id), "写报告")
        res = st.get("result") or {}
        path = res.get("report_path") or res.get("path") or ""
        rel = os.path.relpath(path, vault.vault_root()) if path else "笔记洞察的输出目录"
        return f"用 {len(picked)} 篇笔记写好了报告：`{rel}`"

    # -- 复盘（core/review.py）
    def _review(self, task: dict) -> str:
        self.progress.update("开始复盘", force=True)
        body = {"kind": task["kind"], "days": task["days"], "months": task["months"]}
        if task.get("topic"):
            body["topic"] = task["topic"]
        if task.get("paths"):
            body["paths"] = task["paths"]
        if task.get("tag"):
            body["tag"] = task["tag"]
        job_id = self._ok(self.services.review_run(body))["job_id"]
        st = self._wait(lambda: self.services.review_progress(job_id), "复盘")
        rel = (st.get("result") or {}).get("rel") or (output_layout.reports_rel(vault.vault_root()) + "/复盘/")
        return f"复盘写好了：`{rel}`"

    def _search(self, body: dict) -> dict:
        job_id = self._ok(self.services.notes_search(body))["job_id"]
        self._wait(lambda: self.services.notes_progress(job_id), "检索笔记")
        status, result = self.services.notes_result(job_id)
        if status >= 400 or not isinstance(result, dict):
            raise TaskError("检索结果拿不到")
        return result


# ---------------------------------------------------------------- 一轮轮询

class Queue:
    def __init__(self, services: Any = None, gh_factory=None, sleep=time.sleep):
        self.services = services if services is not None else _direct_services()
        self.sleep = sleep
        self._gh_factory = gh_factory or (lambda: GitHub(repo_slug(), token()))
        self._me = ""
        self._busy_until: dict[int, float] = {}
        self._busy_noted: set[int] = set()
        self._started = False
        self.last_poll = 0.0
        self.last_error = ""

    def _gh(self) -> GitHub:
        if not token():
            raise TaskError("没有 GitHub 令牌：设环境变量 SPARK_GITHUB_TOKEN，或存成 ~/.spark/keys/github.key")
        return self._gh_factory()

    def poll_once(self) -> int:
        """看一轮 Issue，按创建顺序一次跑一个。返回这一轮跑完（成功或失败）的任务数。"""
        gh = self._gh()
        if not self._me:
            self._me = gh.me()
        issues = gh.open_tasks()
        self.last_poll = time.time()
        if not self._started:
            # 刚启动：上次退出时还标着「进行中」的，任务已经跟着进程没了
            for issue in issues:
                if RUNNING_LABEL in _labels(issue):
                    self._fail(gh, issue["number"], "电脑上的 Spark 重启了，这个任务中断了。点重试会从头再跑。")
            self._started = True
            issues = gh.open_tasks()
        done = 0
        for issue in issues:
            labels = _labels(issue)
            number = issue["number"]
            if labels & {RUNNING_LABEL, FAILED_LABEL}:
                continue
            if (issue.get("user") or {}).get("login") != self._me:
                continue   # 别人开的（比如协作者）一律不接
            if self._busy_until.get(number, 0) > time.time():
                continue
            done += self._handle(gh, issue)
        return done

    def _handle(self, gh: GitHub, issue: dict) -> int:
        number = issue["number"]
        try:
            task = parse(issue.get("body") or "")
        except TaskError as e:
            # gone：写的是搬家时进了废纸篓的文件夹（别名表的 trashed），跟 api_v1、数据线一样回 gone
            self._fail(gh, number, f"任务内容有问题：{e}", kind="gone" if e.kind == "gone" else "rejected")
            return 1
        gh.add_label(number, RUNNING_LABEL)
        progress = Progress(gh, number)
        try:
            text = Runner(self.services, progress, sleep=self.sleep).run(task)
        except Busy:
            # 电脑上正跑着别的大任务：退回等待，过一会儿再来
            gh.remove_label(number, RUNNING_LABEL)
            self._busy_until[number] = time.time() + BUSY_RETRY_SECONDS
            if number not in self._busy_noted:   # 只说一次，不每两分钟刷一条
                self._busy_noted.add(number)
                gh.comment(number, status_comment("waiting", "电脑上正在跑别的任务，等它结束再开始"))
            return 0
        except TaskError as e:
            gh.remove_label(number, RUNNING_LABEL)
            self._fail(gh, number, str(e), progress, kind=e.kind)
            return 1
        except Exception as e:  # noqa: BLE001
            gh.remove_label(number, RUNNING_LABEL)
            self._fail(gh, number, f"意外错误：{e}", progress)
            return 1
        self._busy_until.pop(number, None)
        self._busy_noted.discard(number)
        extra = {"applied_sha": task["_applied_sha"]} if task.get("_applied_sha") else {}
        body = status_comment("done", f"完成：{text}", **extra)
        if progress.comment_id:
            gh.edit_comment(progress.comment_id, body)
        else:
            gh.comment(number, body)
        gh.remove_label(number, RUNNING_LABEL)
        gh.close(number)
        return 1

    def _fail(self, gh: GitHub, number: int, reason: str, progress: Optional[Progress] = None, kind: str = "rejected") -> None:
        body = status_comment("failed", f"没成功：{reason}", kind=kind)
        try:
            if progress and progress.comment_id:
                gh.edit_comment(progress.comment_id, body)
            else:
                gh.comment(number, body)
            gh.add_label(number, FAILED_LABEL)
        except TaskError:
            pass


# ---------------------------------------------------------------- 后台线程

_THREAD: dict = {"queue": None}
_WAKE = threading.Event()
_STATE = {"checking": False, "next_poll": 0.0, "last_check": 0.0}


def _check(q: "Queue") -> None:
    _STATE["checking"] = True
    try:
        q.poll_once()
        q.last_error = ""
    except TaskError as e:
        q.last_error = str(e)
    except Exception as e:  # noqa: BLE001
        q.last_error = f"意外错误：{e}"
    finally:
        _STATE["checking"] = False


def start(services: Any = None) -> None:
    """spark.py 启动时调一次。services 不给就是 core/services/direct.DIRECT。所有检查都在这一个线程里做，不会两轮同时跑。
    定时：按设置的间隔看；手动：只在 trigger() 时看；改了设置不用重启。"""
    if _THREAD["queue"] is not None:
        return
    q = Queue(services)
    _THREAD["queue"] = q

    def loop() -> None:
        while True:
            # 下一次定时检查 = 上一次检查 + 间隔；间隔改了马上按新的算。刚开启（还没查过）就先查一次
            m = mode()
            _STATE["next_poll"] = (_STATE["last_check"] + poll_minutes() * 60) if m == "auto" else 0.0
            wait = _STATE["next_poll"] - time.time() if m == "auto" else SETTINGS_RECHECK_SECONDS
            woken = _WAKE.wait(timeout=max(0.0, min(wait, SETTINGS_RECHECK_SECONDS)))
            _WAKE.clear()
            m = mode()
            due = m == "auto" and time.time() >= _STATE["last_check"] + poll_minutes() * 60
            if (woken and m) or due:
                _check(q)
                _STATE["last_check"] = time.time()

    threading.Thread(target=loop, daemon=True, name="spark-remote-tasks").start()


def trigger() -> str:
    """设置页「现在检查」：叫醒后台线程马上看一轮。返回不能检查的原因，能检查返回空串。"""
    if not mode():
        return "先在设置里打开「手机上添加的任务」并保存"
    if not token():
        return "还没有 GitHub 令牌：设环境变量 SPARK_GITHUB_TOKEN，或存成 ~/.spark/keys/github.key"
    if _THREAD["queue"] is None:
        return "后台检查没有启动（Spark 需要用 spark.py 启动）"
    if _STATE["checking"]:
        return "正在检查，等这一轮结束"
    _WAKE.set()
    return ""


def status() -> dict:
    q = _THREAD["queue"]
    return {"enabled": enabled(), "mode": mode(), "minutes": poll_minutes(), "repo": repo_slug(),
            "has_token": bool(token()), "token_source": keys.source_of(TOKEN_PROVIDER),
            "checking": _STATE["checking"], "next_poll": _STATE["next_poll"] if mode() == "auto" else 0,
            "last_poll": q.last_poll if q else 0, "last_error": q.last_error if q else ""}
