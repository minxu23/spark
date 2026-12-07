"""持久化订阅列表：一个 JSON 文件，记录长期跟踪的信息源和它们的类别。

两种订阅放在同一个文件里，用 kind 区分，页面上各看各的：
- "track"：「信息跟进」的信息源。新内容逐条出笔记 + 一份跨订阅的本批简报，
  文件夹在 输出目录/信息跟进/订阅名/（新布局是 输出目录/信息/订阅名/，规则在 core/layout）；
- "podcast"：「Podcast 跟进」的节目。新单集走跟临时链接同一套逐期处理，刷新
  节目总结，文件夹就是 输出目录/节目名/（新布局是 播客/节目名/）——跟手动处理同一个节目是同一个文件夹，
  以前处理过的单集照样算已处理。

跟每个订阅文件夹里的 .manifest.json 是两回事——manifest 记的是"这个源已经
处理过哪些条目"，这个文件记的是"我在跟哪些源、分在什么类别、落到哪个文件夹、
哪些条目被我明确忽略了"。"有没有新内容"每次现读 manifest 现算（见 apps/summit/tracking.py）。

文件放在哪由 core/paths 定（名字 "subscriptions"）：迁移前是仓库里的 apps/summit/subscriptions.json，
迁移后（tools/migrate_state.py）是 $SPARK_HOME/subscriptions.json。每次读改写开头定一次位置，
拿着 paths.state_lock("subscriptions")，迁移工具搬家时就不会有人往旧位置写。
以前这个模块在 apps/summit/subscriptions_store.py，那里留了一个别名，老的 import 照样能用。

位置也能由调用方显式给（云端第 1 步第 2 批）：读写函数都收一个可选的 location=Location(文件, 锁目录)。
- 不传：跟以前逐字节一样（STORE_PATH、core/paths 的旧位置优先、$SPARK_HOME/locks/ 里的锁、取名对照表）。
- 传了：只读写 location.path，跨进程锁在 location.lock_dir 里（锁文件名跟默认的一样，state-subscriptions.lock），
  不看 STORE_PATH、不调 core/paths 的 resolve / spark_home / lock_dir，也不读写取名对照表（core/show_names 是
  $SPARK_HOME 下整台一份；传了位置时取名只按订阅列表和磁盘上已有的文件夹算，改了名不记）。
- 一份数据一把锁：同一个进程里同一个订阅列表文件（按真实路径认）先后用了两个锁目录，报 paths.LockDirConflict。
  不传参的读改写也记下它用的文件和锁目录，所以显式传了默认文件、却给了别的锁目录也会报错。
  跨进程查不了：不同进程要给同一个文件配同一个锁目录，由调用方（云端的配置）保证。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

from core import atomic, layout, paths, show_names
from core.filenames import sanitize_filename

# 测试用：设成一个路径就只用它（不看 core/paths 的新旧位置，也不拿跨进程锁）。平时是 None。
STORE_PATH: str | None = None

# 信息订阅的产出统一放在输出根目录下的这个子目录里，跟会议/播客的目录分开。目录规则在 core/layout：
# 新布局叫「信息」，老布局叫「信息跟进」，新订阅的位置按库里实际用的那个（layout.track_dirname）。
# TRACK_DIRNAME 这个名字还留着老布局的值，只给老测试按老布局拼路径；写路径的代码都已改用
# layout.track_dirname(输出目录)、认目录用 layout.is_track_dir（第 2 批），新代码别用它。
TRACK_DIRNAME = layout.LEGACY_TRACK_DIRNAME
BRIEF_DIRNAME = layout.BRIEF_DIRNAME

KINDS = ("track", "podcast")

# 忽略列表只需要盖住 feed 里还会出现的条目；feed 一般只保留最近几十条，
# 留个上限免得文件无限变大。
MAX_IGNORED_IDS = 2000

_LOCK = threading.Lock()

# folder 可以改（比如想挪到别的位置），但不会因为改名字而自动变——订阅的历史
# （manifest、已生成的笔记）跟着 folder 走，改名不该让它"失忆"。
_EDITABLE_FIELDS = {"name", "category", "folder", "auto_check", "url", "source_type", "dialogue", "host_name",
                    "skip_shorts", "backlog_cutoff", "backlog_skip"}
# backlog_cutoff、backlog_skip：信息订阅第一次检查记下的积压界线和界线那天挡掉的条目（apps/summit/tracking.first_check_cutoff）


def is_dialogue(sub: dict) -> bool:
    """Podcast 订阅是不是对谈节目（主持人 + 嘉宾）。老订阅没有这个字段：按是算——
    播客绝大多数是访谈，标题里又很少写「访谈/对话」，靠标题认会把整理稿全弄成不分人的。"""
    return sub.get("dialogue") is not False


def default_folder(output_dir: str, name: str, kind: str = "track") -> str:
    """订阅默认的文件夹。名字按 core/filenames 清洗（pipeline.sanitize_filename 是同一个对象）。
    - podcast：节目文件夹，跟 pipeline.process_job 的 输出目录/节目名 一致。输出目录本身是「会议/」「播客/」
      （设置给的分层默认目录）就直接放在下面；已有同名节目（core/layout.resolve_show）就用它；输出目录是分层的 Spark/（有 会议/ 或 播客/）就放进 播客/；
      老布局照旧放在输出目录下（core/layout.default_show_root）。
    - track：输出目录/<信息 或 信息跟进>/订阅名（core/layout.track_dirname）。"""
    if kind == "podcast":
        # 已有同名节目（播客/、会议/ 或根目录老位置；迁移做了一半时老节目还在根目录）：用它，跟它共用历史
        spark = _spark_root(output_dir)
        existing = layout.resolve_show(spark, sanitize_filename(name)) if spark else ""
        if existing:
            return os.path.join(spark, *existing.split("/"))
        if os.path.basename(os.path.normpath(output_dir)) in layout.CONTAINERS:
            return os.path.join(output_dir, sanitize_filename(name))
        return os.path.join(layout.default_show_root(output_dir, "series"), sanitize_filename(name))
    return os.path.join(output_dir, layout.track_dirname(output_dir), sanitize_filename(name))


def _spark_root(output_dir: str) -> str:
    """输出目录对应的 Spark/：输出目录是「会议/」「播客/」时取上一级。"""
    norm = os.path.normpath(output_dir) if output_dir else ""
    return os.path.dirname(norm) if os.path.basename(norm) in layout.CONTAINERS else norm


def normalize_kind(kind) -> str:
    return kind if kind in KINDS else "track"


def _migrate(item: dict) -> bool:
    changed = False
    if item.get("kind") not in KINDS:
        # 有 podcast 订阅之前的都是信息跟进的
        item["kind"] = "track"
        changed = True
    if not item.get("folder"):
        item["folder"] = default_folder(item.get("output_dir") or "", item.get("name") or "untitled", item["kind"])
        changed = True
    if not isinstance(item.get("ignored_ids"), list):
        item["ignored_ids"] = []
        changed = True
    if not isinstance(item.get("auto_check"), bool):
        # 有这个开关之前的订阅都是每次自动检查的，保持原样
        item["auto_check"] = True
        changed = True
    return changed


class DuplicateSubscription(ValueError):
    """这个链接已经订阅过了。放在锁里查：批量导入要探测好几分钟，开始时读的
    那份清单早就不是最新的了。"""


class StoreCorrupt(RuntimeError):
    """subscriptions.json 读不出来。不能当成"没有订阅"——那样下一次添加就会把
    原文件整个覆盖掉，所有订阅一起丢。"""


@dataclass(frozen=True)
class Location:
    """调用方显式给的订阅列表位置：文件和跨进程锁的目录，两个都要给，转成绝对路径。
    同一个文件始终配同一个锁目录（见模块说明「一份数据一把锁」）。"""
    path: str
    lock_dir: str

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path:
            raise ValueError("订阅列表的文件不能为空")
        object.__setattr__(self, "path", os.path.abspath(self.path))
        object.__setattr__(self, "lock_dir", paths.explicit_lock_dir(self.lock_dir))


def store_path(location: Optional[Location] = None) -> str:
    """这一次该读写的订阅列表文件（只用来显示、排查；读改写走 _store）。传了 location 就是它的文件。"""
    if location is not None:
        return location.path
    return STORE_PATH or paths.resolve("subscriptions")


# 当前这次读改写用的文件：_store 里定好，_load_locked / _save_locked 用同一个，中途不换位置
_CURRENT: list[str] = []

# 订阅列表文件（paths.same_dir_key 的写法）-> (锁目录的比较键, 是不是显式传的)。规则同 core/manifest._LOCK_DIRS。
_LOCK_DIRS: dict[str, tuple[str, bool]] = {}


def _claim_lock_dir(path: str, lock_dir: str, explicit: bool) -> None:
    """记下这个订阅列表文件用的锁目录；跟以前用过的不同、且有一次是显式传的，报 paths.LockDirConflict。
    调用方拿着 _LOCK。"""
    key, dkey = paths.same_dir_key(path), paths.same_dir_key(lock_dir)
    prev = _LOCK_DIRS.get(key)
    if prev is not None and prev[0] != dkey and (explicit or prev[1]):
        raise paths.LockDirConflict(f"同一个订阅列表文件不能用两个锁目录：{path}（之前用的是 {prev[0]}）")
    _LOCK_DIRS[key] = (dkey, explicit or (prev is not None and prev[0] == dkey and prev[1]))


@contextmanager
def _store(location: Optional[Location] = None) -> Iterator[None]:
    with _LOCK:
        if location is not None:
            _claim_lock_dir(location.path, location.lock_dir, True)
            with paths.state_lock("subscriptions", locks_dir=location.lock_dir):
                _CURRENT.append(location.path)
                try:
                    yield
                finally:
                    _CURRENT.pop()
            return
        if STORE_PATH:
            _CURRENT.append(STORE_PATH)
            try:
                yield
            finally:
                _CURRENT.pop()
            return
        with paths.state_lock("subscriptions"):
            current = paths.resolve("subscriptions")
            _claim_lock_dir(current, paths.lock_dir(), False)
            _CURRENT.append(current)
            try:
                yield
            finally:
                _CURRENT.pop()


def _load_locked() -> list[dict]:
    path = _CURRENT[-1]
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise StoreCorrupt(f"订阅列表文件读不出来（{e}），为免覆盖原有订阅，先不做任何修改。"
                           f"请检查或移走 {path} 后再试") from e
    if not isinstance(data, list):
        raise StoreCorrupt(f"订阅列表文件格式不对（应该是一个列表），请检查 {path}")
    # 手改进去的非对象条目没法当订阅用，跳过；保存时也就不再写回去
    data = [item for item in data if isinstance(item, dict)]
    if any([_migrate(item) for item in data]):
        _save_locked(data)
    return data


def _save_locked(items: list[dict]) -> None:
    path = _CURRENT[-1]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic.write_json(path, items, indent=2)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def list_all(kind: str | None = None, *, location: Optional[Location] = None) -> list[dict]:
    """kind 为 None 时返回全部；否则只返回这一种订阅。location 见模块说明，不传跟以前一样（下面各函数同）。"""
    with _store(location):
        items = _load_locked()
    return items if kind is None else [it for it in items if it.get("kind") == kind]


def get(sub_id: str, *, location: Optional[Location] = None) -> dict | None:
    with _store(location):
        for item in _load_locked():
            if item.get("id") == sub_id:
                return item
    return None


def add(*, url: str, name: str, category: str, output_dir: str, source_type: str,
        auto_check: bool = True, kind: str = "track", skip_shorts: bool = False,
        location: Optional[Location] = None, max_name_bytes: Optional[int] = None,
        folder_parent: Optional[str] = None, extra: Optional[dict] = None) -> dict:
    """加一条订阅。Podcast 订阅的名字是库里已有的节目文件夹时沿用原名和原文件夹（_final_name）；
    别的按 core/layout.show_name 的规则定（去掉「 - Videos」，重名时播客加「 Podcast」，再重名接「 2」「 3」）：
    在锁里拿订阅列表和磁盘上已有的名字算，name 和 folder 都用定下来的名字。
    传了 location 时不查也不记取名对照表（core/show_names 是 $SPARK_HOME 下整台一份）。
    max_name_bytes（云端传，个人版不传）：文件夹名按 UTF-8 不超过这么多字节（layout.show_name 的 max_bytes）。
    folder_parent、extra（云端传，个人版不传）：folder_parent 是订阅文件夹的上一级（绝对路径，如 Spark/会议），
    给了就用 <folder_parent>/<定下的名字> 当文件夹，不走 default_folder；extra 是多存进订阅的字段（如 cloud_kind），
    不许盖掉已有的键。不传时跟以前逐字节一样。"""
    kind = normalize_kind(kind)
    item = {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "url": url,
        "name": name,
        "category": category,
        "output_dir": output_dir,
        "folder": "",
        "source_type": source_type,
        "ignored_ids": [],
        # 打开页面 / 点「重新检查」时要不要检查它；关掉的只在手动点「检查」时才查
        "auto_check": bool(auto_check),
        "created_at": _now(),
        # Podcast 订阅：频道里不到 3 分钟的短视频跳过（不勾就当简讯，只写整理稿；见 tracking.find_new）
        "skip_shorts": bool(skip_shorts),
        "last_checked_at": None,
    }
    with _store(location):
        items = _load_locked()
        # 同一个链接可以既在信息跟进里、又在 Podcast 跟进里，各订各的
        # 云端：同一个链接可以既订成播客、又订成会议（cloud_kind 不同）；个人版两边都是 None，跟以前一样
        want_ck = (extra or {}).get("cloud_kind")
        if any(it.get("url") == url and it.get("kind") == kind and it.get("cloud_kind") == want_ck for it in items):
            raise DuplicateSubscription(url)
        final = _final_name(output_dir, name, kind, items, names_table=location is None,
                            max_name_bytes=max_name_bytes)
        item["name"] = final
        item["folder"] = (os.path.join(folder_parent, sanitize_filename(final)) if folder_parent
                          else default_folder(output_dir, final, kind))
        for k, v in (extra or {}).items():
            item.setdefault(k, v)
        items.append(item)
        _save_locked(items)
    if final != name and location is None:   # 改了名：记进取名对照表，同一个原名下次落回这里（core/show_names）
        show_names.remember(_spark_root(output_dir), name, kind, item["folder"])
    return item


def _items_or_empty(location: Optional[Location] = None) -> list[dict]:
    """只读取名用：订阅列表读不出来（坏了、拿不到锁）时当没有（取名只是少避开几个名字，不写订阅列表）。"""
    try:
        return list_all() if location is None else list_all(location=location)
    except (StoreCorrupt, OSError):
        return []


def planned(output_dir: str, name: str, kind: str = "track", *,
            location: Optional[Location] = None, max_name_bytes: Optional[int] = None) -> tuple[str, str]:
    """add() 会定下的 (名字, 文件夹)：锁外先按同一套规则算一遍，给调用方在探测、加订阅之前先查文件夹
    （apps/summit 的 _podcast_folder_problem）。真正加的时候 add() 在锁里再算一次。"""
    kind = normalize_kind(kind)
    final = _final_name(output_dir, name, kind, _items_or_empty(location), names_table=location is None,
                        max_name_bytes=max_name_bytes)
    return final, default_folder(output_dir, final, kind)


def _existing_show(output_dir: str, raw: str) -> bool:
    """库里已经有这个名字的节目文件夹：输出目录下就有，或者别处有（core/layout.resolve_show：播客/、会议/、根目录老位置）。"""
    if not isinstance(raw, str) or not raw.strip():
        return False
    spark = _spark_root(output_dir)
    clean = sanitize_filename(raw)
    return bool((output_dir and os.path.isdir(os.path.join(output_dir, clean)))
                or (spark and layout.resolve_show(spark, clean)))


def _final_name(output_dir: str, name: str, kind: str, items: list[dict], *, names_table: bool = True,
                max_name_bytes: Optional[int] = None) -> str:
    """add() 和 planned() 共用的取名，依次：
    1. Podcast 订阅的名字是库里已有的节目文件夹（比如用「放到」的候选把以前临时链接处理过的「a16z - Videos」订阅回来）：
       沿用原名，default_folder 落回原文件夹，不改名、不新建；
    2. 取名对照表（core/show_names）记过这个原名、记的文件夹还在：沿用那个名字（取名幂等）；
    3. 按 layout.show_name（§2.6）。
    names_table=False（显式传了订阅列表位置）时跳过第 2 步。
    max_name_bytes（云端传）：名字清洗后超过这么多字节时不走第 1 步（截出来的名字可能是另一个节目），
    第 3 步按这个上限截短（layout.show_name 的 max_bytes）。不传时跟以前一样。"""
    too_long = layout.fit_name_bytes(name, max_name_bytes) is not None
    if kind == "podcast" and not too_long and _existing_show(output_dir, name):
        return name
    return (show_names.lookup(_spark_root(output_dir), name, kind) if names_table else None) \
        or layout.show_name(name, kind, layout.taken_names(_spark_root(output_dir), items),
                            **({} if max_name_bytes is None else {"max_bytes": max_name_bytes}))


def new_show_name(output_dir: str, raw: str, kind: str = "series", *,
                  location: Optional[Location] = None) -> str:
    """临时链接、手机交来的一期节目要新建节目文件夹时的名字（§2.6），依次：
    1. 输出目录下已经有这个文件夹、或者别处已有同名节目（core/layout.resolve_show）：原样用（加进已有节目）；
    2. 取名对照表（core/show_names）记过这个原名、记的文件夹还在：沿用那个名字（同一个频道每次落进同一个文件夹）；
    3. 按 layout.show_name 定（去掉「 - Videos」，重名时播客加「 Podcast」……），改了名就记进对照表。
    不建文件夹。传了 location：订阅列表读它，不查也不记取名对照表（跳过第 2 步，改了名不记）。"""
    if not isinstance(raw, str) or not raw.strip() or _existing_show(output_dir, raw):
        return raw
    spark = _spark_root(output_dir)
    known = show_names.lookup(spark, raw, kind) if location is None else None
    if known:
        return known
    final = layout.show_name(raw, kind, layout.taken_names(spark, _items_or_empty(location)))
    if final != raw and location is None:
        show_names.remember(spark, raw, kind, os.path.join(output_dir, sanitize_filename(final)))
    return final


def update(sub_id: str, patch: dict, *, location: Optional[Location] = None) -> dict | None:
    with _store(location):
        items = _load_locked()
        for item in items:
            if item.get("id") == sub_id:
                url = patch.get("url")
                if url and any(it.get("url") == url and it.get("kind") == item.get("kind")
                               and it.get("id") != sub_id for it in items):
                    raise DuplicateSubscription(url)
                for k, v in patch.items():
                    if k in _EDITABLE_FIELDS and v is not None:
                        item[k] = v
                _save_locked(items)
                return item
    return None


def delete(sub_id: str, *, location: Optional[Location] = None) -> bool:
    with _store(location):
        items = _load_locked()
        kept = [it for it in items if it.get("id") != sub_id]
        if len(kept) == len(items):
            return False
        _save_locked(kept)
        return True


def touch_checked(sub_id: str, *, location: Optional[Location] = None) -> None:
    with _store(location):
        items = _load_locked()
        for item in items:
            if item.get("id") == sub_id:
                item["last_checked_at"] = _now()
                _save_locked(items)
                return


def ignore(sub_id: str, entry_ids: list[str], *, location: Optional[Location] = None) -> dict | None:
    """把这些条目标成"不看了"：之后检查新内容时不再列出来。"""
    with _store(location):
        items = _load_locked()
        for item in items:
            if item.get("id") == sub_id:
                new_ids = list(dict.fromkeys(i for i in entry_ids if i))
                kept = [i for i in item["ignored_ids"] if i not in set(new_ids)]
                item["ignored_ids"] = (kept + new_ids)[-MAX_IGNORED_IDS:]
                _save_locked(items)
                return item
    return None


MAX_PLAN_MESSAGES = 30


def set_plan(sub_id: str, plan: dict, ignored_ids: list[str], messages: list | None = None, *,
             location: Optional[Location] = None) -> dict | None:
    """保存 Podcast 订阅的输出计划（见 output_plan），同时换上按计划算好的忽略列表；
    messages 是讨论记录，下次打开计划时接着看。"""
    with _store(location):
        items = _load_locked()
        for item in items:
            if item.get("id") == sub_id:
                item["plan"] = dict(plan, updated_at=_now())
                item["ignored_ids"] = list(dict.fromkeys(i for i in ignored_ids if i))[-MAX_IGNORED_IDS:]
                if messages is not None:
                    item["plan_messages"] = [
                        {"role": "user" if m.get("role") == "user" else "assistant",
                         "content": str(m.get("content") or "")[:4000]}
                        for m in messages if isinstance(m, dict)][-MAX_PLAN_MESSAGES:]
                _save_locked(items)
                return item
    return None


def set_auto_check(sub_ids: list[str], value: bool, *, location: Optional[Location] = None) -> int:
    """批量开关"自动检查"（比如整个类别一起改），返回改了几条。"""
    wanted = set(sub_ids)
    with _store(location):
        items = _load_locked()
        n = 0
        for item in items:
            if item.get("id") in wanted and item.get("auto_check") != bool(value):
                item["auto_check"] = bool(value)
                n += 1
        if n:
            _save_locked(items)
        return n


def rename_category(old: str, new: str, kind: str = "track", *, location: Optional[Location] = None) -> int:
    """把这一种订阅里这个类别下所有订阅的 category 批量改成新值，返回改了几条。
    两种订阅的类别各管各的：信息跟进里改名不动 Podcast 跟进里同名的类别。"""
    old = (old or "").strip()
    new = (new or "").strip()
    kind = normalize_kind(kind)
    with _store(location):
        items = _load_locked()
        n = 0
        for item in items:
            if item.get("category") == old and item.get("kind") == kind:
                item["category"] = new
                n += 1
        if n:
            _save_locked(items)
        return n
