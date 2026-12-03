"""公共库在哪、建骨架（云端第 1 步方案第 6 节）。

<数据根目录>/public/ 下：
- subscriptions.json：公共订阅列表（core/subscriptions_store 的格式）；
- vault/Spark/：公共库，播客/ 信息/ 会议/ 报告/，格式跟个人版的笔记库一样；
- state/locks/：订阅列表和各处理记录的跨进程锁（锁不放进库里）；
- tmp/：留给处理中的临时文件。

所有路径都从数据根目录推出来，不读 SPARK_HOME、设置、个人版的笔记库。

skeleton() 和 marker_text() 定义骨架有哪些目录、什么权限、标记写什么；ensure() 和 admin init 都按它建。
ensure() 只建缺的目录和缺的布局标记，已有的一律不动、不覆盖。worker 和 sub add 在用公共库前调它。
admin init（第 7 批，cloud/admin/init.py）在空的数据根目录里按 skeleton() 逐个独占地建，建完再调
ensure() 核对：ensure() 返回空列表，说明两边对骨架的认识一致。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

from core import atomic, layout, output_layout

PUBLIC_DIR = "public"
VAULT_DIR = "vault"
STATE_DIR = "state"
LOCKS_DIR = "locks"
TMP_DIR = "tmp"
SUBSCRIPTIONS_FILE = "subscriptions.json"
PRIVATE_MODE = 0o700
VAULT_MODE = 0o755        # 公共库的文件夹；外人进不来靠数据根目录的 0700
MARKER_MODE = 0o644
# 公共库按新布局建：有 会议/ 或 播客/，core/layout.is_layered 就认作分层布局
VAULT_TOP_DIRS = (layout.SERIES_DIR, layout.TRACK_DIRNAME, layout.SUMMIT_DIR, layout.REPORTS_DIRNAME)

# 云端新建的文件名按 UTF-8 最多这么多字节（第 7b 批）。ext4 上一个名字最多 255 字节；core/atomic 写文件时
# 先写「<文件名>.<32 位十六进制>.tmp」，多 37 字节，200 + 37 = 237。播客单集的 _EN、重名的 _2 都算在 200 以内
# （各处自己留位置）。
NAME_MAX_BYTES = 200
# 订阅文件夹名的上限：节目总结是「<文件夹名>.md」，留出 .md，总结的文件名也不超过 NAME_MAX_BYTES
FOLDER_MAX_BYTES = NAME_MAX_BYTES - len(".md")


# 相对数据根目录的两个位置。第 5 批的 cloud/api/public.py 也用这两个（合入后改成从这里取）：
# 公共库根目录（清单里的路径以 Spark/ 开头）、公共订阅列表。
VAULT_REL = f"{PUBLIC_DIR}/{VAULT_DIR}"
SUBSCRIPTIONS_REL = f"{PUBLIC_DIR}/{SUBSCRIPTIONS_FILE}"


def vault_root(data_root: str) -> str:
    """公共库根目录：<数据根目录>/public/vault。"""
    return os.path.join(os.path.abspath(data_root), *VAULT_REL.split("/"))


def subscriptions_path(data_root: str) -> str:
    """公共订阅列表：<数据根目录>/public/subscriptions.json。"""
    return os.path.join(os.path.abspath(data_root), *SUBSCRIPTIONS_REL.split("/"))


@dataclass(frozen=True)
class PublicLibrary:
    data_root: str
    root: str                 # <数据根目录>/public
    vault_root: str           # <数据根目录>/public/vault
    spark_dir: str            # <数据根目录>/public/vault/Spark：订阅的 output_dir
    subscriptions_path: str   # <数据根目录>/public/subscriptions.json
    state_dir: str
    locks_dir: str            # 订阅列表、处理记录、图片来源表的锁都在这里
    tmp_dir: str


def locate(data_root: str) -> PublicLibrary:
    if not isinstance(data_root, str) or not data_root:
        raise ValueError("数据根目录不能为空")
    data_root = os.path.abspath(data_root)
    root = os.path.join(data_root, PUBLIC_DIR)
    vault = vault_root(data_root)
    state_dir = os.path.join(root, STATE_DIR)
    return PublicLibrary(
        data_root=data_root, root=root, vault_root=vault,
        spark_dir=os.path.join(vault, layout.SPARK_DIRNAME),
        subscriptions_path=subscriptions_path(data_root),
        state_dir=state_dir, locks_dir=os.path.join(state_dir, LOCKS_DIR),
        tmp_dir=os.path.join(root, TMP_DIR),
    )


def _mkdir(path: str, mode: int = 0o755) -> bool:
    """建一个目录（上级要已经在）；已有就不动。不跟着符号链接走：已有的是链接就报错。返回是不是新建的。"""
    if os.path.islink(path):
        raise FileExistsError(f"这里是符号链接，不当目录用：{path}")
    try:
        os.mkdir(path, mode)
        return True
    except FileExistsError:
        if not os.path.isdir(path):
            raise
        return False


def skeleton(lib: PublicLibrary) -> list[tuple[str, int]]:
    """公共库骨架的目录和权限 [(绝对路径, 权限)]，上级排在下级前面。布局标记另见 marker_text()。"""
    dirs = [(lib.root, PRIVATE_MODE), (lib.state_dir, PRIVATE_MODE), (lib.locks_dir, PRIVATE_MODE),
            (lib.tmp_dir, PRIVATE_MODE), (lib.vault_root, VAULT_MODE), (lib.spark_dir, VAULT_MODE)]
    return dirs + [(os.path.join(lib.spark_dir, name), VAULT_MODE) for name in VAULT_TOP_DIRS]


def marker_text() -> str:
    """报告新布局标记 Spark/报告/.layout 的内容（同 tools/relayout_output.py）。"""
    return json.dumps(output_layout.marker_content(), ensure_ascii=False)


def ensure(lib: PublicLibrary) -> list[str]:
    """建公共库的目录和布局标记，返回新建了哪些（相对数据根目录）。数据根目录要已经存在。
    已有的目录、文件、标记一律不动。"""
    if not os.path.isdir(lib.data_root):
        raise FileNotFoundError(f"数据根目录不存在：{lib.data_root}")
    made = []
    for path, mode in skeleton(lib):
        if _mkdir(path, mode):
            made.append(path)
    marker = output_layout.marker_path(lib.vault_root)
    if not os.path.lexists(marker):
        atomic.write_text(marker, marker_text())
        made.append(marker)
    return [os.path.relpath(p, lib.data_root) for p in made]
