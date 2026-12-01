"""报告（原 output/）在笔记库里的位置规则，只在这里定（docs/output目录整理方案.md §2、§5.2）。

两种布局都认（过渡期，迁移工具 tools/relayout_output.py 跑之前是老布局）：

    老布局                                  新布局
    output/<报告>、output/<文件夹>/          Spark/报告/洞察分析/<报告>、Spark/报告/洞察分析/<YYYYMMDD 主题>/
    output/复盘/                            Spark/报告/复盘/
    Spark/信息/简报/（或 信息跟进/简报/）     Spark/报告/简报/

新老判断：看迁移标记 Spark/报告/.layout（一个普通文件）在不在，每次现查（迁移后不用重启服务）。
- 标记由迁移工具 tools/relayout_output.py（第 6 批）在 --apply 搬完、别名表写好之后最后一步写，内容用 marker_content()；
  --undo 第一步删掉它（先切回老布局再往回搬）。
- 只有一个空的或别人建的 Spark/报告/（没有标记）不算新布局，一切照旧走 output/。
- 标记是点开头的文件，会跟着同步到手机（cable_sync、github_sync 只跳过点开头的文件夹），手机可以用同一个判断。
路径参数 rel 都相对笔记库根目录（「Spark/…」「output/…」），用「/」分隔。
这个模块只读磁盘，不写；只导入 core/layout（它只导入 core/filenames），哪里都能导入它。
"""

from __future__ import annotations

import datetime as _dt
import os
import re
import unicodedata
from typing import Iterable, Optional, Union

from core import layout

SPARK_DIRNAME = layout.SPARK_DIRNAME
LEGACY_REPORTS_DIRNAME = "output"   # 老布局：库根目录的 output/（同 core/vault.REPORTS_DIRNAME，tests 核对一致）
REPORTS_DIR = "报告"                 # 新布局：Spark/报告/（也在 core/layout.OTHER_TOP_DIRS 里，不当节目）
INSIGHT_DIR = "洞察分析"             # 笔记洞察的报告
BRIEF_DIR = "简报"                   # 信息订阅生成的信息简报（同 core/layout.BRIEF_DIRNAME）
REVIEW_DIR = "复盘"                  # 复盘（同 core/review.OUT_SUBDIR）
SUB_DIRS = (INSIGHT_DIR, BRIEF_DIR, REVIEW_DIR)
REPORTS_REL = f"{SPARK_DIRNAME}/{REPORTS_DIR}"   # 新布局报告根（相对库根）

FOLDER_MAX_BYTES = 150   # 报告文件夹名的上限（同 apps/notes2insight/output_paths.topic_directory）
MAX_NUMBER = 1000        # 重名时「 2」「 3」…最多试到这里，再重名抛 ValueError（防死循环）
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')   # 同 topic_directory 的清洗规则
_DATE8 = re.compile(r"[0-9]{8}\Z")


# ---------------------------------------------------------------- 新老判断、目录

def _parts(rel: str) -> list[str]:
    return [p for p in unicodedata.normalize("NFC", str(rel or "")).replace("\\", "/").split("/") if p]


LAYOUT_MARKER = ".layout"           # 新布局的标记：Spark/报告/.layout（迁移工具写，见模块说明）
MARKER_VERSION = 1


def marker_content() -> dict:
    """迁移工具写进标记文件的内容（JSON）。判断只看文件在不在，不看内容。"""
    return {"version": MARKER_VERSION, "layout": f"{SPARK_DIRNAME}/{REPORTS_DIR}"}


def _marked(reports_dir: str) -> bool:
    return os.path.isfile(os.path.join(reports_dir, LAYOUT_MARKER))


def marker_path(vault_root: str) -> str:
    """标记文件的绝对路径：<库>/Spark/报告/.layout。"""
    return os.path.join(vault_root, SPARK_DIRNAME, REPORTS_DIR, LAYOUT_MARKER)


def is_new_layout(vault_root: str) -> bool:
    """新布局：迁移标记 <库>/Spark/报告/.layout 是个文件。每次现查。只有 Spark/报告/ 文件夹、没有标记不算。"""
    return _marked(os.path.join(vault_root, SPARK_DIRNAME, REPORTS_DIR))


def reports_rel(vault_root: str) -> str:
    """报告根（相对库根）：新布局「Spark/报告」，老布局「output」。"""
    return REPORTS_REL if is_new_layout(vault_root) else LEGACY_REPORTS_DIRNAME


def reports_root(vault_root: str) -> str:
    """报告根（绝对路径）：迁移过（有标记）是 <库>/Spark/报告，没迁移是 <库>/output（迁移前行为不变）。"""
    return os.path.join(vault_root, *reports_rel(vault_root).split("/"))


def insight_root(vault_root: str) -> str:
    """笔记洞察报告的上一级：新布局 Spark/报告/洞察分析；老布局照旧是 output/ 本身（报告平铺在里面）。"""
    if is_new_layout(vault_root):
        return os.path.join(reports_root(vault_root), INSIGHT_DIR)
    return reports_root(vault_root)


def review_dir(vault_root: str) -> str:
    """复盘目录：<报告根>/复盘（老布局 output/复盘，新布局 Spark/报告/复盘）。"""
    return os.path.join(reports_root(vault_root), REVIEW_DIR)


def brief_dir_in(spark_dir: str) -> str:
    """信息简报目录，参数是 Spark 目录（信息订阅写的那个目录，可能不在库里）。
    <spark_dir>/报告/.layout 在（迁移过）：<spark_dir>/报告/简报。不在：老写法 <spark_dir>/<信息 或 信息跟进>/简报（core/layout.track_dirname）。"""
    if _marked(os.path.join(spark_dir, REPORTS_DIR)):
        return os.path.join(spark_dir, REPORTS_DIR, BRIEF_DIR)
    return os.path.join(spark_dir, layout.track_dirname(spark_dir), layout.BRIEF_DIRNAME)


def brief_dir(vault_root: str) -> str:
    """信息简报目录（绝对路径）：新布局 Spark/报告/简报，老布局 Spark/信息/简报（或 信息跟进/简报）。"""
    return brief_dir_in(os.path.join(vault_root, SPARK_DIRNAME))


# ---------------------------------------------------------------- 只看路径的判断（两种布局都认）

def _report_tail(rel: str) -> Optional[list[str]]:
    """rel 在报告根下：返回报告根下面的各段（可能为空列表，即报告根本身）；不在返回 None。点开头的段不算。"""
    parts = _parts(rel)
    if parts[:2] == [SPARK_DIRNAME, REPORTS_DIR]:
        tail = parts[2:]
    elif parts[:1] == [LEGACY_REPORTS_DIRNAME]:
        tail = parts[1:]
    else:
        return None
    return None if any(p.startswith(".") for p in tail) else tail


def is_brief(rel: str) -> bool:
    """信息简报（文件或子路径）：Spark/报告/简报/x，或老位置 Spark/信息/简报/x、Spark/信息跟进/简报/x。
    简报目录本身不算。点开头的（.cache/）不算。"""
    parts = _parts(rel)
    if len(parts) < 4 or parts[0] != SPARK_DIRNAME or any(p.startswith(".") for p in parts[3:]):
        return False
    return (parts[1:3] == [REPORTS_DIR, BRIEF_DIR]
            or (parts[1] in layout.TRACK_DIRNAMES and parts[2] == layout.BRIEF_DIRNAME))


def report_kind(rel: str) -> str:
    """报告根下的东西是哪一类：brief（简报）、review（复盘）、insight（洞察分析）；不是报告返回空串。
    老布局 output/ 下除了 复盘/ 都算 insight；新布局 Spark/报告/ 下只认三个子目录里面的。
    老位置的简报（Spark/信息/简报/）也给 brief。根目录本身、子目录本身给空串。"""
    if is_brief(rel):
        return "brief"
    tail = _report_tail(rel)
    if not tail:
        return ""
    new = _parts(rel)[0] == SPARK_DIRNAME
    head = tail[0]
    if head == REVIEW_DIR:
        return "review" if len(tail) >= 2 else ""
    if new:
        return "insight" if head == INSIGHT_DIR and len(tail) >= 2 else ""
    return "insight"


def is_report(rel: str) -> bool:
    """洞察分析报告或复盘（简报不算）：老布局 output/ 下、新布局 Spark/报告/洞察分析/ 和 复盘/ 下。"""
    return report_kind(rel) in ("insight", "review")


def is_reports_path(rel: str) -> bool:
    """rel 在报告根下（含根本身、含简报）：output/…、Spark/报告/…。"""
    return _report_tail(rel) is not None


def is_review_file(rel: str) -> bool:
    """复盘目录下直接的一篇 .md（两种布局）：output/复盘/x.md、Spark/报告/复盘/x.md。不带 .. 和点开头的段。"""
    tail = _report_tail(rel)
    parts = _parts(rel)
    return (tail is not None and len(tail) == 2 and tail[0] == REVIEW_DIR and tail[1].endswith(".md")
            and ".." not in parts)


def to_layout(rel: str, new: bool, track_dirname: str = "信息") -> str:
    """报告、复盘、简报的路径换成某一种布局的写法（手机交来的路径和电脑现在的布局不一致时用）：
    new=True：output/复盘/x → Spark/报告/复盘/x；output/<其余> → Spark/报告/洞察分析/<其余>；
              Spark/信息/简报/x（或 信息跟进/简报/x）→ Spark/报告/简报/x。
    new=False：反过来；简报换回 Spark/<track_dirname>/简报/x。
    不是报告、复盘、简报（report_kind 给空串）的，和已经是这种写法的，原样返回。
    注意：迁移时整组搬进「YYYYMMDD 主题」文件夹的报告，旧路径要先过别名表（core/vault_moves 的 files），这里只是兜底。"""
    kind = report_kind(rel)
    if not kind:
        return rel
    parts = _parts(rel)
    if "/".join(parts) != unicodedata.normalize("NFC", str(rel)):
        return rel   # 带反斜杠、空段、开头的「/」：_parts 会悄悄改正，这里原样返回，让沙盒检查照旧拒绝
    is_new = parts[:2] == [SPARK_DIRNAME, REPORTS_DIR]
    if new == is_new:
        return rel
    if new:
        if kind == "brief":
            out = [SPARK_DIRNAME, REPORTS_DIR, BRIEF_DIR] + parts[3:]
        elif kind == "review":
            out = [SPARK_DIRNAME, REPORTS_DIR] + parts[1:]
        else:
            out = [SPARK_DIRNAME, REPORTS_DIR, INSIGHT_DIR] + parts[1:]
    else:
        tail = parts[2:]
        if kind == "brief":
            out = [SPARK_DIRNAME, track_dirname, layout.BRIEF_DIRNAME] + tail[1:]
        elif kind == "review":
            out = [LEGACY_REPORTS_DIRNAME] + tail
        else:
            out = [LEGACY_REPORTS_DIRNAME] + tail[1:]
    return "/".join(out)


def in_new_reports(path: str) -> bool:
    """绝对路径 path 在迁移过（有标记）的某个 Spark/报告/ 里面（含它本身）。不看是哪个库：
    笔记洞察的输出目录可以在设置里改，按目录自己所在的位置判断。"""
    cur = os.path.abspath(os.path.expanduser(path))
    while True:
        parent = os.path.dirname(cur)
        if os.path.basename(cur) == REPORTS_DIR and os.path.basename(parent) == SPARK_DIRNAME and _marked(cur):
            return True
        if parent == cur:
            return False
        cur = parent


# ---------------------------------------------------------------- 报告文件夹名

def clean_topic(topic: str) -> str:
    """主题的清洗（同 topic_directory）：控制字符和 <>:"/\\|?* 换成 _，去掉首尾空格和点；清洗完是空串抛 ValueError。"""
    name = _BAD_CHARS.sub("_", unicodedata.normalize("NFC", str(topic or "")).strip()).strip(" .")
    if not name:
        raise ValueError("分析主题中需要包含有效的文字")
    return name


def _date8(date: Union[str, _dt.date]) -> str:
    if isinstance(date, (_dt.date, _dt.datetime)):
        return date.strftime("%Y%m%d")
    s = str(date or "").strip()
    if not _DATE8.match(s):
        raise ValueError(f"日期要写成 8 位 YYYYMMDD：{date!r}")
    _dt.datetime.strptime(s, "%Y%m%d")   # 不存在的日期抛 ValueError
    return s


def _cut(name: str, max_bytes: int) -> str:
    while len(name.encode("utf-8")) > max_bytes:
        name = name[:-1]
    return name.rstrip(" .")


def _key(name: str) -> str:
    """比较文件夹名：NFC、不分大小写（APFS 默认不分大小写，NFC/NFD 视为相同）。"""
    return unicodedata.normalize("NFC", name).casefold()


def folder_name(date: Union[str, _dt.date], topic: str, taken: Iterable[str] = ()) -> str:
    """报告文件夹名「YYYYMMDD 主题」（日期后空一格；§1.2、§5.2）。
    主题按 clean_topic 清洗；整个名字不超过 150 字节（超了截主题）。
    跟 taken 里的名字重名（NFC、不分大小写）时，在后面加「 2」「 3」…（§5.2 第 4 条）。"""
    base = _cut(f"{_date8(date)} {clean_topic(topic)}", FOLDER_MAX_BYTES)
    keys = {_key(t) for t in taken if isinstance(t, str)}
    if _key(base) not in keys:
        return base
    for n in range(2, MAX_NUMBER + 1):
        suffix = f" {n}"
        name = _cut(base, FOLDER_MAX_BYTES - len(suffix.encode("utf-8"))) + suffix
        if _key(name) not in keys:
            return name
    raise ValueError(f"重名太多：{base}")


_FOLDER_RE = re.compile(r"([0-9]{8}) (.+)\Z")


def topic_folders(names: Iterable[str], topic: str) -> list[tuple[str, str]]:
    """names 里属于这个主题的报告文件夹：(日期8位, 文件夹名)，按日期从新到旧（同一天按名字）。
    认「YYYYMMDD 主题」和重名加号的「YYYYMMDD 主题 2」…（后者要求同一天同主题的不带号文件夹也在 names 里；主题按 folder_name 同样清洗、截断后比较，NFC、不分大小写）。"""
    names = [n for n in names if isinstance(n, str)]
    existing = {_key(n) for n in names}
    out = []
    for name in names:
        m = _FOLDER_RE.match(unicodedata.normalize("NFC", name))
        if not m:
            continue
        try:
            base = folder_name(m.group(1), topic)
        except ValueError:
            continue
        key = _key(name)
        hit = key == _key(base)
        if not hit:
            nm = re.match(r"(.*) ([0-9]+)\Z", unicodedata.normalize("NFC", name))
            # 末尾的「 N」只有在同一天、同主题有不带号的文件夹时才当重名编号；否则「AI 2」是另一个主题
            if nm and 2 <= int(nm.group(2)) <= MAX_NUMBER and _key(base) in existing:
                suffix = f" {nm.group(2)}"
                hit = _key(nm.group(1) + suffix) == _key(_cut(base, FOLDER_MAX_BYTES - len(suffix.encode("utf-8"))) + suffix)
        if hit:
            out.append((m.group(1), name))
    out.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return out
