"""手机交来的修改能不能落盘：判断规则只有一份（docs/电脑端演进方案.md 决定 7）。

从 core/remote_tasks.py 搬来，只搬不改，原处转出。GitHub 任务队列、数据线同步（core/cable_sync.py 经
remote_tasks.save_file 走到这里）、以后的 HTTP 接口都只是传输方式，收不收用这里同一套：
- 按基准版本校验：same_version（电脑上这篇还是手机改之前的某一版）、bases；
- 冲突判定：contained（手机这份已经在电脑现在这版里）、known（电脑上同名的是不是同一篇）；
- 冲突副本：keep_phone_version 存进 note-conflicts/、报 conflict / taken；
- 墓碑：deleted_before（删掉过的这篇还建不建）。墓碑和文件版本的记录本身在 core/clips.py，这里只读、不改规则。
- 路径：save_path_ok、delete_path_ok。

写节目、写信息文章、写文件的动作留在 remote_tasks。这里不导入 apps/。
"""

from __future__ import annotations

import contextvars
import hashlib
import os
import sys
import time

from core import atomic
from core import clips
from core import jottings
from core import output_layout
from core import vault
from core import vault_moves
from core.errors import TaskError

MAX_SAVE_PATH = 300
REVIEW_DIR = f"{vault.REPORTS_DIRNAME}/复盘"   # 老布局的复盘目录；判断一律用 is_review_file（两种布局都认）


# ---------------------------------------------------------------- 路径

def is_review_file(path: str) -> bool:
    """复盘目录下直接的一篇 .md：output/复盘/x.md，或迁移后的 Spark/报告/复盘/x.md（core/output_layout）。"""
    return output_layout.is_review_file(path)


def save_path_ok(path: str) -> bool:
    """output/ 下的 .md、Spark/报告/洞察分析/ 和 Spark/报告/复盘/ 下的 .md（迁移后的报告，core/output_layout.is_report），
    或 Spark/剪藏/ 下的一篇，相对路径、不带 .. 和点开头的文件夹、不带反斜杠和控制字符。"""
    if len(path) > MAX_SAVE_PATH or "\\" in path:
        return False
    if not path.startswith(vault.REPORTS_DIRNAME + "/") and not clips.is_clip_path(path) \
            and not (path.startswith(output_layout.REPORTS_REL + "/") and output_layout.is_report(path)):
        return False
    parts = path.split("/")
    if not path.endswith(".md") or any(not p or p.startswith(".") or p.strip() != p for p in parts):
        return False
    return not any(ord(ch) < 32 for ch in path)


def delete_path_ok(path: str) -> bool:
    """手机上能删的：复盘目录（output/复盘/ 或 Spark/报告/复盘/）下直接的一篇 .md，一篇文章（剪藏、论文、信息文章，
    见 clips.is_article_path），一条随手记。"""
    if clips.is_article_path(path):
        return ".." not in path.split("/")
    if jottings.is_path(path):
        return True
    if not (is_review_file(path) and save_path_ok(path)):
        return False
    # 新布局的复盘路径，只在笔记库迁移过（有标记）时收
    return not path.startswith(output_layout.REPORTS_REL + "/") or output_layout.is_new_layout(vault.vault_root())


# ---------------------------------------------------------------- 基准版本、冲突判定

def bases(task: dict) -> list[str]:
    return ([task["base"]] if task.get("base") else []) + [b for b in task.get("bases") or [] if b != task.get("base")]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def same_version(root: str, rel: str, task: dict, current: bytes) -> bool:
    """电脑上这篇还是手机改之前的某一版：bases 里有它的指纹；或者是迁移前那一版（clips.migrated_from）；
    或者 base 是手机之前交来的那份、电脑收下时只接回了时间行（clips.same_content）；
    或者是笔记库搬家（分层）时改写前那一版（core/vault_moves.rewritten_from：别名表的 rewritten）。不看时间。"""
    h = sha(current)
    moves = vault_moves.load()
    return any(b == h or clips.migrated_from(root, rel, b, current) or clips.same_content(root, rel, b, h)
               or vault_moves.rewritten_from(rel, b, h, moves) for b in bases(task))


def contained(root: str, rel: str, task: dict, current: bytes) -> bool:
    """手机这份的内容已经在电脑现在这版里：一模一样；或者它收下时写成的就是现在这版；
    或者它是现在这版的祖先（后来一次从它改来的修改已经收下，clips.ancestors）。不看时间。"""
    h, c = sha(current), sha(task["content"].encode("utf-8"))
    return c == h or clips.same_content(root, rel, c, h) or c in clips.ancestors(root, rel, h)


def known(root: str, rel: str, task: dict) -> bool:
    """这次交来的这份、或者它是从哪几版改来的（bases），电脑的修改记录里见过：说明电脑上这个文件跟它是同一篇。
    都没见过：电脑上同名的是另一篇（另一台设备同一天、同一个开头写的随手记）。"""
    mine = set(bases(task)) | {sha(task["content"].encode("utf-8"))}
    for e in clips.load_edits(root, clips._journal_folder(rel)).get(rel, []):
        if mine & ({e.get("after"), e.get("content")} | set(e.get("ancestors") or [])):
            return True
    return False


# ---------------------------------------------------------------- 墓碑

def _clear_deleted(root: str, rel: str) -> None:
    try:
        clips.clear_deleted(root, rel)
    except clips.JournalError as e:
        print(f"警告：{e}", file=sys.stderr)


def deleted_before(task: dict, root: str, rel: str) -> str:
    """手机上删掉过这篇（墓碑），电脑上现在也没有。返回空串表示照常存。
    - restore（手机废纸篓里放回原处）：墓碑清掉，照常存（文件不存在就建出来）；它取消的删除任务记下（cancels），晚到也不执行；
    - 任务的 key 在墓碑里（手机删之前交的那几个存）→ 算做过、不建；
    - 内容正好是删掉的某一版：
      · 不带 new 的 → 删之前交的旧任务，算做过、不建；
      · 带 new、有 key 但 key 不在墓碑里 → 用户删了以后又新做了一篇一字不差的（老格式只记日期的剪藏会这样）：照常建，墓碑清掉；
      · 带 new、没有 key（老版手机）→ 分不清是旧任务还是新做的：宁可不建，任务失败（gone）、手机上任务页标着没成功，不悄悄等；
    - 内容是新的、但它是从删掉的那几版改来的（bases 都在墓碑里）→ gone，不建，手机上那一版留着；
    - 别的（重新剪藏、重新写一条，收录时刻不同，内容跟删掉的不一样）照常存。"""
    if not delete_path_ok(rel):
        return ""
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if os.path.commonpath([full, root]) != root or os.path.exists(full):
        return ""
    tomb = clips.deleted_shas(root, rel)
    keys = clips.deleted_keys(root, rel)
    if not tomb and not keys:
        return ""
    if task.get("restore"):
        _clear_deleted(root, rel)
        return ""
    if task.get("key") and (task["key"] in keys or task["key"] in clips.seen_keys(root, rel)):
        return f"这篇在电脑上已经删了（移进了废纸篓），这一份是删之前交的，没再建：`{rel}`"
    if sha(task["content"].encode("utf-8")) in tomb:
        if not task.get("new"):
            return f"这篇在电脑上已经删了（移进了废纸篓），这一份是删之前交的，没再建：`{rel}`"
        if task.get("key"):
            _clear_deleted(root, rel)
            return ""
        raise TaskError(f"这篇刚在手机上删过，这一份跟删掉的一字不差，分不清是不是删之前交的，没再建：`{rel}`。"
                        "要放回来，请用手机「设置 → 废纸篓」里的放回原处", kind="gone")
    if bases(task) and set(bases(task)) <= tomb:
        raise TaskError(f"电脑上已经没有这篇了（删了、移进了废纸篓），这次修改没存：`{rel}`", kind="gone")
    return ""


# ---------------------------------------------------------------- 冲突副本

def note_conflicts_dir() -> str:
    from core import settings
    return os.path.join(os.path.dirname(settings.settings_path()), "note-conflicts")


# 冲突副本文件夹的总量上限（字节）。默认不限（数据线、GitHub 任务队列照旧）；/api/v1/ 在自己的请求里设上
# （core/api_v1/sync.py）。超了不存副本、任务失败（kind=conflicts_full），不删已有的副本。
CONFLICTS_CAP: contextvars.ContextVar = contextvars.ContextVar("spark_conflicts_cap", default=None)


def conflicts_size(folder: str) -> int:
    """冲突副本文件夹里普通文件的总大小。文件夹不存在算 0。"""
    total = 0
    try:
        with os.scandir(folder) as it:
            for e in it:
                try:
                    if e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except FileNotFoundError:
        return 0
    return total


def keep_phone_version(folder: str, rel: str, content: str, kind: str = "conflict") -> None:
    """两边都改过：电脑上的不动，手机这一版存进 folder（note-conflicts/），报错让手机上看得到。
    kind=taken：手机上新建的一篇，电脑上这个名字已经是另一篇（手机换个名字重交，见手机 Vault.moveNewJotting）。
    folder 由调用方给：remote_tasks._keep_phone_version 传 remote_tasks.note_conflicts_dir()（测试换的是那个名字）。"""
    cap = CONFLICTS_CAP.get()
    if cap is not None and conflicts_size(folder) + len(content.encode("utf-8")) > cap:
        raise TaskError(f"冲突副本已经超过 {cap // (1024 * 1024)}MB，手机这一版没存：`{rel}`。"
                        "先处理掉 note-conflicts 里的旧副本再重交", kind="conflicts_full")
    os.makedirs(folder, exist_ok=True)
    stem = os.path.splitext(os.path.basename(rel))[0]
    keep = os.path.join(folder, f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}.md")
    n = 2
    while os.path.exists(keep):   # 同一秒里第二份：另起名字，不盖掉上一份
        keep = os.path.join(folder, f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}-{n}.md")
        n += 1
    atomic.write_text(keep, content)
    if kind == "taken":
        err = TaskError(f"电脑上这个名字已经是另一篇了，没覆盖：`{rel}`。手机上的版本存在 {keep}", kind="taken")
    else:
        err = TaskError(f"电脑上这篇在手机改之后又变过，没覆盖：`{rel}`。手机上的版本存在 {keep}", kind="conflict")
    err.conflict_copy = keep   # 冲突副本的完整路径：/api/v1/ 只把文件名带回客户端（core/api_v1/sync.py）
    raise err
