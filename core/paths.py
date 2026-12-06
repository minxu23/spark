"""Spark 运行状态放在哪：一个地方说了算（B9）。

运行状态（订阅列表、待续跑的会议计划、笔记洞察的缓存）以前写在仓库里各 app 的目录下，
现在搬到 SPARK_HOME（默认 ~/.spark）。

SPARK_HOME 之内改过名的目录（HOME_RENAMES）：resolve 发现旧名目录还在、新名不存在，就地改名成新名。

SPARK_HOME 怎么定（先到先得）：
1. 环境变量 SPARK_HOME；
2. 环境变量 SPARK_SETTINGS_FILE 所在的目录——测试、临时起的第二个实例只设了它，状态也跟着走，
   跟 core/cable_sync._spark_home、core/manifest.lock_dir 的老规矩一致；
3. ~/.spark。
设置文件（core/settings.settings_path）：SPARK_SETTINGS_FILE > $SPARK_HOME/settings.json > ~/.spark/settings.json。
处理记录的锁（core/manifest.lock_dir）仍跟着设置文件所在目录。只设 SPARK_HOME 时三者在同一个目录。

新旧位置怎么选（resolve，每次调用现算，不在导入时定死）：旧位置优先。
- 旧位置有 → 用旧位置（还没迁移，照旧读写；迁移拷完、还没改名就停了，也还是旧位置）；
- 旧位置没有 → 用新位置（迁移做完，旧的已改名成 *.migrated；或新装机器）。
为什么旧位置优先：没有旧文件的副本或 worktree 里起的服务会先建出新位置。要是新位置优先，
主服务马上转去读那份新文件，原来的订阅就被藏掉了。旧位置优先时，只有迁移工具把旧文件改名以后，
程序才转去用新位置；改名在 state_lock 里做。所以任何时候只有一个位置会被写。
真正的搬家由 tools/migrate_state.py 做（默认只预览）。

写入方读改写一个状态文件时拿 state_lock(name)：跨进程的 flock。迁移工具拷贝、核对、改名时也拿它，
写入方就不会在「拷完、改名前」往旧位置写进东西。缓存（insight_cache）不拿锁：丢了重算就是。
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from typing import Iterator

HOME_ENV = "SPARK_HOME"
SETTINGS_ENV = "SPARK_SETTINGS_FILE"   # 跟 core/settings.SETTINGS_ENV 是同一个
DEFAULT_HOME = "~/.spark"

# 旧位置都相对仓库根目录。测试把它指到临时目录（conftest），不碰仓库里真实的状态文件。
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 名字 -> (旧位置：相对仓库根目录, 新位置：相对 SPARK_HOME, 是不是目录, 是不是缓存)
STATES: dict[str, tuple[str, str, bool, bool]] = {
    "subscriptions": ("apps/summit/subscriptions.json", "subscriptions.json", False, False),
    "pending_meetings": ("apps/summit/.state/pending_meetings.json", "state/pending_meetings.json", False, False),
    # 整个 .cache 目录：笔记库索引 index.json、摘要卡 digests/、检索记录 search_history.json
    "insight_cache": ("apps/insight/.cache", "cache/insight", True, True),
}

# 迁移旧版目录名，2027 年后可删。名字 -> 旧版相对 SPARK_HOME 的位置（只有改名，不换父目录以外的东西）。
HOME_RENAMES: dict[str, str] = {
    "insight_cache": "cache/notes2insight",
}

MIGRATED_SUFFIX = ".migrated"


def spark_home(environ=None) -> str:
    """environ 只给测试用：传一个字典就按它推导，不读也不改进程级环境变量。"""
    if environ is None:
        environ = os.environ
    env = environ.get(HOME_ENV)
    if env:
        return os.path.abspath(os.path.expanduser(env))
    settings_file = environ.get(SETTINGS_ENV)
    if settings_file:
        return os.path.dirname(os.path.abspath(os.path.expanduser(settings_file)))
    return os.path.expanduser(DEFAULT_HOME)


def new_path(name: str) -> str:
    return os.path.join(spark_home(), *STATES[name][1].split("/"))


def legacy_path(name: str) -> str:
    return os.path.join(REPO_DIR, *STATES[name][0].split("/"))


def _rename_home_legacy(name: str) -> None:
    """SPARK_HOME 里的旧名目录还在、新名没有：改名成新名。失败（跨盘、没权限、并发抢先）就保持原样，
    调用方照旧用新位置，旧目录里的东西不会丢。"""
    rel = HOME_RENAMES.get(name)
    if not rel:
        return
    src = os.path.join(spark_home(), *rel.split("/"))
    dst = new_path(name)
    if os.path.isdir(src) and not os.path.lexists(dst):
        try:
            os.rename(src, dst)
        except OSError:
            pass


def resolve(name: str) -> str:
    """这个状态这一次该读写哪个位置（规则见模块说明：旧位置优先）。一次读改写只调一次，用同一个结果。"""
    old = legacy_path(name)
    if os.path.lexists(old):
        return old
    _rename_home_legacy(name)
    return new_path(name)


def is_dir_state(name: str) -> bool:
    return STATES[name][2]


def is_cache(name: str) -> bool:
    return STATES[name][3]


def lock_dir() -> str:
    return os.path.join(spark_home(), "locks")


class LockDirConflict(RuntimeError):
    """同一份数据在同一个进程里先后用了两个不同的锁目录。两个目录就是两把锁，并发写会互相看不见，所以直接报错。
    core/subscriptions_store（按订阅列表文件）、core/manifest（按处理记录的文件夹）在拿锁前查。"""


def explicit_lock_dir(locks_dir: str) -> str:
    """调用方传进来的锁目录：不能是空串（空串会落到当前目录），转成绝对路径。不读任何全局。"""
    if not isinstance(locks_dir, str) or not locks_dir:
        raise ValueError("锁目录不能为空")
    return os.path.abspath(locks_dir)


def same_dir_key(folder: str) -> str:
    """判断两个目录是不是同一个：真实路径，NFC 规范化，大小写折叠（跟 core/manifest.lock_key 同一套）。"""
    import unicodedata
    return unicodedata.normalize("NFC", os.path.realpath(folder)).casefold()


@contextlib.contextmanager
def state_lock(name: str, *, blocking: bool = True, locks_dir: str | None = None) -> Iterator[bool]:
    """跨进程锁住一个状态文件。不可重入：同一进程里别嵌套拿同一把（调用方外面再套 threading 锁）。
    blocking=False 时拿不到就 yield False，不等。
    locks_dir：锁文件放在哪个目录（云端传自己的数据目录）。不传就是 lock_dir()（$SPARK_HOME/locks），跟以前一样。
    锁文件名只看 name：同一个状态文件，调用方要始终给同一个锁目录，否则就是两把锁。"""
    folder = lock_dir() if locks_dir is None else explicit_lock_dir(locks_dir)
    os.makedirs(folder, exist_ok=True)
    fd = os.open(os.path.join(folder, f"state-{name}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
