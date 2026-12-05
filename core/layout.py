"""笔记库 Spark/ 下的目录规则，只在这里定（docs/笔记库分层方案.md §2.1、§2.5、§2.6）。

两种布局都认（过渡期，迁移工具 tools/relayout_vault.py 跑之前是老布局）：

    老布局（平铺）                      新布局（分层）
    Spark/<节目>/                       Spark/会议/<会议>/、Spark/播客/<节目>/
    Spark/信息跟进/<订阅>/              Spark/信息/<订阅>/
    Spark/剪藏/ 论文/ 笔记/             不变

路径参数（rel）都相对 Spark/，用「/」分隔，不带开头的「Spark/」（要从笔记库相对路径转过来用 spark_rel）。
这个模块只读磁盘（is_layered 等现查），不写；不导入别的业务模块（只用 core/filenames），哪里都能导入它。
"""

from __future__ import annotations

import os
import unicodedata
from typing import Iterable, Optional

from core.filenames import fit_bytes, sanitize_filename

SPARK_DIRNAME = "Spark"            # 同 core/vault.SPARK_DIRNAME（这里不导入 vault，tests/test_layout.py 核对一致）
MANIFEST_NAME = ".manifest.json"   # 同 core/manifest.path 的文件名（同上）

SUMMIT_DIR = "会议"                # 新布局：会议型节目（处理记录 content_type = summit）
SERIES_DIR = "播客"                # 新布局：节目型（series）
CONTAINERS = (SUMMIT_DIR, SERIES_DIR)
TRACK_DIRNAME = "信息"             # 新布局：信息订阅
LEGACY_TRACK_DIRNAME = "信息跟进"  # 老布局：信息订阅
TRACK_DIRNAMES = (TRACK_DIRNAME, LEGACY_TRACK_DIRNAME)
BRIEF_DIRNAME = "简报"             # <信息>/简报：跨订阅的本批简报，不是订阅
REPORTS_DIRNAME = "报告"           # 新布局的报告根 Spark/报告/（core/output_layout.REPORTS_DIR；docs/output目录整理方案.md §2.2）
VAULT_DIRNAME = "保险箱"           # Spark/保险箱/：加密文章（core/vault_box.VAULT_DIR；docs/方案-保险箱.md §3.1）
# 剪藏、论文（core/clips.CLIP_DIRS）、随手记（core/jottings.DIRNAME）、报告（core/output_layout）、保险箱。都不是节目
OTHER_TOP_DIRS = ("剪藏", "论文", "笔记", REPORTS_DIRNAME, VAULT_DIRNAME)
# 不能当节目、订阅文件夹名的名字（§2.6 规则 2）
RESERVED_NAMES = (*CONTAINERS, *TRACK_DIRNAMES, *OTHER_TOP_DIRS, BRIEF_DIRNAME)

VIDEOS_SUFFIX = " - Videos"        # YouTube 频道标签页的标题尾巴（§2.6 规则 1）
PODCAST_SUFFIX = " Podcast"        # 播客类重名时加（§2.6 规则 3）
PODCAST_KINDS = ("podcast", "series")   # 订阅的 podcast、处理记录的 series（临时链接新建节目）


# ---------------------------------------------------------------- 路径

def spark_rel(path: str) -> Optional[str]:
    """笔记库相对路径「Spark/x/y」→「x/y」；不在 Spark/ 下返回 None。「Spark」本身返回空串。"""
    p = str(path or "").replace("\\", "/").strip("/")
    if p == SPARK_DIRNAME:
        return ""
    if p.startswith(SPARK_DIRNAME + "/"):
        return p[len(SPARK_DIRNAME) + 1:]
    return None


def _parts(rel: str) -> list[str]:
    return [p for p in str(rel or "").replace("\\", "/").split("/") if p]


def is_vault_rel(rel: str) -> bool:
    """rel（相对 Spark/）在保险箱 Spark/保险箱/ 里面，含文件夹本身。会读正文的地方（搜索、相关推荐、综述、讨论、
    标签整理、补摘要翻译）一律按它跳过（docs/方案-保险箱.md §6）。"""
    parts = _parts(rel)
    return bool(parts) and unicodedata.normalize("NFC", parts[0]) == VAULT_DIRNAME


def is_vault_path(path: str) -> bool:
    """同 is_vault_rel，path 相对笔记库根目录（Spark/保险箱/…）。"""
    rel = spark_rel(path)
    return rel is not None and is_vault_rel(rel)


def in_vault_dir(path: str) -> bool:
    """任意路径（绝对或相对）里有连着的「Spark/保险箱」两段：在保险箱里。根目录不定的扫描（笔记洞察）用它。"""
    parts = [unicodedata.normalize("NFC", p) for p in str(path or "").replace("\\", "/").split("/") if p]
    return any(a == SPARK_DIRNAME and b == VAULT_DIRNAME for a, b in zip(parts, parts[1:]))


def is_track_dir(name: str) -> bool:
    """Spark/ 下第一层的信息订阅目录（新名「信息」、老名「信息跟进」）。"""
    return name in TRACK_DIRNAMES


def is_track_folder(rel: str) -> bool:
    """一个信息订阅的文件夹：<信息>/<订阅>（不是简报、不点开头），新老名字都认。"""
    parts = _parts(rel)
    return (len(parts) == 2 and is_track_dir(parts[0])
            and parts[1] != BRIEF_DIRNAME and not parts[1].startswith("."))


def is_track_article(rel: str) -> bool:
    """信息文章：<信息>/<订阅>/x.md（不含简报、<订阅>/<订阅>.md 总览页、点开头的、子文件夹里的）。"""
    parts = _parts(rel)
    if len(parts) != 3 or not is_track_folder("/".join(parts[:2])) or not parts[2].endswith(".md"):
        return False
    return not parts[2].startswith(".") and parts[2] != parts[1] + ".md"


def layer_of(rel: str) -> str:
    """rel 落在哪一层（只看路径，不读磁盘）：
    summit（会议/…）、series（播客/…）、track（信息/… 或 信息跟进/…）、other（剪藏、论文、笔记）、
    legacy（根目录老位置的节目）；Spark 本身、点开头的返回空串。容器本身（「会议」「播客」）也按它那一层给。"""
    parts = _parts(rel)
    if not parts or parts[0].startswith("."):
        return ""
    top = parts[0]
    if top == SUMMIT_DIR:
        return "summit"
    if top == SERIES_DIR:
        return "series"
    if is_track_dir(top):
        return "track"
    if top in OTHER_TOP_DIRS:
        return "other"
    return "legacy"


def show_of(rel: str) -> str:
    """rel 属于哪个节目文件夹或信息订阅文件夹（相对 Spark/）：会议/X、播客/Y、信息/Z（或 信息跟进/Z、<信息>/简报），
    老布局是根目录的 X。不属于任何一个（剪藏、论文、笔记、容器本身、点开头的）返回空串。
    只给一段时当文件夹名看。所有「parts[1] 是节目」的写法都换成它。"""
    parts = _parts(rel)
    layer = layer_of(rel)
    if layer in ("summit", "series", "track"):
        return "/".join(parts[:2]) if len(parts) >= 2 and not parts[1].startswith(".") else ""
    if layer == "legacy":
        return parts[0]
    return ""


def show_label(rel: str) -> str:
    """show_of 的最后一段（节目名、会议名、订阅名）；不属于节目返回空串。"""
    show = show_of(rel)
    return show.rsplit("/", 1)[-1] if show else ""


def is_show_folder(rel: str) -> bool:
    """rel 本身就是一个节目文件夹（会议/X、播客/Y，或根目录老位置的 X）。只看路径。"""
    parts = _parts(rel)
    layer = layer_of(rel)
    if layer in ("summit", "series"):
        return len(parts) == 2 and not parts[1].startswith(".")
    return layer == "legacy" and len(parts) == 1


# ---------------------------------------------------------------- 节目的种类

def classify_show(manifest: Optional[dict]) -> str:
    """summit 还是 series：处理记录的 content_type 说了算；没写的，有 event_dates 算会议，别的算节目
    （同 tools/vault_layout_inventory.kind_of）。"""
    m = manifest if isinstance(manifest, dict) else {}
    ct = m.get("content_type")
    if ct in ("summit", "series"):
        return ct
    return "summit" if m.get("event_dates") else "series"


def default_parent(content_type: str) -> str:
    """新布局下新节目放在哪个容器：summit → 会议，其它 → 播客。"""
    return SUMMIT_DIR if content_type == "summit" else SERIES_DIR


# ---------------------------------------------------------------- 读磁盘

def _subdirs(d: str) -> list[str]:
    try:
        return sorted(n for n in os.listdir(d) if not n.startswith(".") and os.path.isdir(os.path.join(d, n)))
    except OSError:
        return []


def is_layered(spark_dir: str) -> bool:
    """新布局：Spark/会议/ 或 Spark/播客/ 在。每次现查（迁移后不用重启服务）。"""
    return any(os.path.isdir(os.path.join(spark_dir, c)) for c in CONTAINERS)


def track_dirname(spark_dir: str) -> str:
    """这个库里信息订阅放在哪个目录名下：「信息」在用它，否则「信息跟进」在用它；都不在时新布局用「信息」、
    老布局用「信息跟进」。"""
    for name in TRACK_DIRNAMES:
        if os.path.isdir(os.path.join(spark_dir, name)):
            return name
    return TRACK_DIRNAME if is_layered(spark_dir) else LEGACY_TRACK_DIRNAME


def default_show_root(spark_dir: str, content_type: str) -> str:
    """新节目文件夹的上一级：新布局按类型进 会议/ 或 播客/（§2.5）；老布局照旧是 Spark/ 本身。"""
    if is_layered(spark_dir):
        return os.path.join(spark_dir, default_parent(content_type))
    return spark_dir


def show_dirs(spark_dir: str) -> list[str]:
    """磁盘上所有节目文件夹（相对 Spark/，排好序）：会议/*、播客/*，以及根目录下不是保留名、带处理记录的老位置。"""
    out = [f"{c}/{n}" for c in CONTAINERS for n in _subdirs(os.path.join(spark_dir, c))]
    out += [n for n in _subdirs(spark_dir)
            if n not in RESERVED_NAMES and os.path.isfile(os.path.join(spark_dir, n, MANIFEST_NAME))]
    return sorted(out)


def track_dirs(spark_dir: str) -> list[str]:
    """磁盘上所有信息订阅文件夹（相对 Spark/，排好序，不含简报）：信息/*、信息跟进/*。"""
    return sorted(f"{t}/{n}" for t in TRACK_DIRNAMES for n in _subdirs(os.path.join(spark_dir, t))
                  if n != BRIEF_DIRNAME)


def resolve_show(spark_dir: str, ref: str) -> str:
    """找一个已有节目文件夹（相对 Spark/）：ref 可以是「播客/Y」「会议/X」，也可以只是一段名字（老版手机只发名字），
    一段名字依次找 播客/、会议/、根目录老位置。找不到、写法不对返回空串。"""
    parts = _parts(ref)
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        return ""
    if len(parts) == 2:
        rel = "/".join(parts)
        return rel if is_show_folder(rel) and os.path.isdir(os.path.join(spark_dir, *parts)) else ""
    if len(parts) != 1:
        return ""
    name = parts[0]
    if name in RESERVED_NAMES:
        return ""
    for rel in (f"{SERIES_DIR}/{name}", f"{SUMMIT_DIR}/{name}", name):
        if os.path.isdir(os.path.join(spark_dir, *rel.split("/"))):
            return rel
    return ""


# ---------------------------------------------------------------- 取名（§2.6）

def name_key(name: str) -> str:
    """比较名字用：按 sanitize_filename 清洗，NFC，不分大小写（APFS 默认不分大小写，NFC/NFD 视为相同）。"""
    return unicodedata.normalize("NFC", sanitize_filename(name)).casefold()


NAME_MAX = 120          # 同 core/filenames.sanitize_filename 的默认 maxlen：名字超过它会被截掉
MAX_NUMBER = 1000      # 「 2」「 3」…最多试到这里，再重名就抛 ValueError（保险，不许死循环）


def _suffixed(base: str, suffix: str, max_bytes: Optional[int] = None) -> str:
    """base 接上 suffix。先把 base 截短给 suffix 留出位置，免得 sanitize_filename 截到 NAME_MAX 时把 suffix 截掉
    （截掉以后「 2」「 3」全等于 base，重名永远解不开）。sanitize_filename 只会让名字变短，按原长算够用。
    max_bytes（云端传）：再按 UTF-8 字节截 base，接上 suffix 以后整个不超过 max_bytes 字节（不切开字符）。"""
    head = base[:max(0, NAME_MAX - len(suffix))].rstrip()
    if max_bytes is not None:
        head = fit_bytes(head, max_bytes - len(suffix.encode("utf-8")))
    return head + suffix


def _numbered(base: str, suffix: str, keys: set[str], max_bytes: Optional[int] = None) -> str:
    """base + suffix + 「 2」「 3」…里第一个不重名的。截短的是 base，suffix 和数字整段留着。"""
    for n in range(2, MAX_NUMBER + 1):
        cand = _suffixed(base, f"{suffix} {n}", max_bytes)
        if name_key(cand) not in keys:
            return cand
    raise ValueError(f"名字重名太多，接到「 {MAX_NUMBER}」还重名：{base[:60]}")


def show_name(raw: str, kind: str, taken: Iterable[str], *, max_bytes: Optional[int] = None) -> str:
    """新订阅、新节目的名字。纯函数，taken 由调用方给（taken_names）。
    1. 原名末尾是「 - Videos」（大小写照原样比）就去掉。
    2. 去掉后跟 taken 不重名就用它。
    3. 重名：播客类（podcast、series）先试「<名> Podcast」；再重名接「 2」「 3」…（播客类接在「<名> Podcast」后面）。
    4. 信息订阅（track）、会议（summit）不加「 Podcast」，直接接「 2」「 3」。
    5. 原名没有「 - Videos」：原样返回，重名照现在的行为（订阅跟已有节目共用文件夹），这里不管；
       只有原名本身是保留名（会议、播客、信息……）时接「 2」「 3」，不许建出 Spark/播客/ 这样的文件夹
       （老库会被 is_layered 认成新布局）。
    名字长度：接后缀前先把名字截短（_suffixed），接到「 1000」还重名抛 ValueError。
    max_bytes（云端传，个人版不传）：清洗后的名字按 UTF-8 不超过这么多字节，接上「 Podcast」「 2」也不超过。
    名字被截短了，截出来的又跟 taken 重名：不按第 5 条共用那个文件夹（那是另一个节目），接「 2」「 3」。
    名字本来就不超过上限时，结果跟不传一样。"""
    raw = raw if isinstance(raw, str) else ""
    keys = {name_key(t) for t in taken if isinstance(t, str) and t}
    text = raw.strip()
    if not text.endswith(VIDEOS_SUFFIX) or not text[:-len(VIDEOS_SUFFIX)].rstrip():
        reserved = {name_key(r) for r in RESERVED_NAMES}
        if name_key(raw) in reserved:
            return _numbered(sanitize_filename(raw), "", keys | reserved, max_bytes)
        cut = fit_name_bytes(raw, max_bytes)
        if cut is None:
            return raw
        return cut if name_key(cut) not in keys else _numbered(cut, "", keys, max_bytes)
    base = text[:-len(VIDEOS_SUFFIX)].rstrip()
    base = fit_name_bytes(base, max_bytes) or base
    if name_key(base) not in keys:
        return base
    suffix = PODCAST_SUFFIX if kind in PODCAST_KINDS else ""
    if suffix and name_key(_suffixed(base, suffix, max_bytes)) not in keys:
        return _suffixed(base, suffix, max_bytes)
    return _numbered(base, suffix, keys, max_bytes)


def fit_name_bytes(raw: str, max_bytes: Optional[int]) -> Optional[str]:
    """清洗后的名字（sanitize_filename）超过 max_bytes 字节时，返回按字节截短的清洗后名字；
    没超、或 max_bytes 为 None 时返回 None（调用方照原来的名字走）。"""
    if max_bytes is None:
        return None
    clean = sanitize_filename(raw)
    cut = fit_bytes(clean, max_bytes)
    return None if cut == clean else cut


def taken_names(spark_dir: str, subscriptions: Iterable[dict] = ()) -> set[str]:
    """§2.6 规则 2 的「已有的」：订阅的 name 和 folder 的最后一段；会议/、播客/、信息/（及老名 信息跟进/）下的文件夹名；
    根目录老位置的文件夹（不是保留名的）；保留名。只读。"""
    out: set[str] = set(RESERVED_NAMES)
    for sub in subscriptions or ():
        if not isinstance(sub, dict):
            continue
        for v in (sub.get("name"), os.path.basename(os.path.normpath(sub.get("folder") or "")) if sub.get("folder") else ""):
            if isinstance(v, str) and v:
                out.add(v)
    if spark_dir:
        for d in (*CONTAINERS, *TRACK_DIRNAMES):
            out.update(_subdirs(os.path.join(spark_dir, d)))
        out.update(n for n in _subdirs(spark_dir) if n not in RESERVED_NAMES)
    return out
