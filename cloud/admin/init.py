"""spark-cloud admin init：建数据根目录（云端第 1 步方案第 6 节、8.3 节、9.2 节第 16 步）。

默认只预览：列出要建的目录、文件和权限，不写任何东西。加 --apply 才建。

建出来的样子（权限以这里为准）：

    <数据根目录>/                 0700（已有的空目录也收紧到 0700）
    ├── db/                       0700
    │   ├── spark.sqlite3         0600  建好并迁移到最新
    │   └── backup/               0700  每天导出的库副本（第 8 批的定时器用）
    ├── public/                   0700  公共库骨架：cloud/public/library.skeleton()
    │   ├── state/ state/locks/   0700
    │   ├── tmp/                  0700
    │   └── vault/ vault/Spark/{播客,会议,信息,报告}/   0755
    │       └── Spark/报告/.layout                     0644  报告新布局的标记
    ├── users/                    0700  留给第 2 步
    ├── tmp/                      0700
    └── cloud.json                0600  最后写；不含钥匙

分工：公共库骨架有哪些目录、什么权限、标记写什么，由 cloud/public/library.py 定（skeleton()、marker_text()）。
init 负责数据根目录、db、users、tmp、cloud.json、权限，并按 skeleton() 建公共库骨架；建完调一次
library.ensure() 核对，它必须什么都不用补。

不覆盖、不删除：
- 数据根目录里已有任何东西（ext4 新盘根目录自带的 lost+found 目录除外），停下，说明原因，什么都不写。
- 数据根目录是符号链接、不是目录、不归当前用户、上级目录不在，停下。
- 每个目录用 mkdir 建、每个文件用 O_CREAT|O_EXCL 建，都相对已打开的上级目录（dir_fd），打开目录时带
  O_NOFOLLOW。检查之后有人抢先放了同名的东西或换成符号链接，建的那一步失败并停下，不会写到数据根目录外面，
  也不会盖掉别人的东西。中途失败不回滚（回滚就要删东西）：输出里列出已经建了哪些，由人决定怎么处理。

钥匙不写进 cloud.json：cloud.json 只写 cloud/config.FILE_KEYS 里的项。钥匙的环境变量只看转写钥匙在不在
（不读值），用来提示下面这句。

Spark Cloud 暂不支持转写（用户 2026-12-03 定）：给了 --asr-api-base、--asr-model（或对应的环境变量），
或者环境里有 SPARK_CLOUD_ASR_API_KEY，只提示一句「Spark Cloud 暂不支持转写，转写配置被忽略」，
不核对、不报错，也不写进 cloud.json。
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from typing import Optional

from cloud import config
from cloud import db
from cloud.db import connection as db_connection
from cloud.public import library
from core import layout, output_layout

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

ROOT_MODE = 0o700
PRIVATE_MODE = 0o700
CONFIG_MODE = 0o600
ALLOWED_EXISTING = ("lost+found",)    # ext4 新盘挂载点的根目录自带；只认目录，不认文件或链接
DB_REL = f"{db_connection.DB_DIR}/{db_connection.DB_FILE}"
SHOW_EXISTING = 10                    # 停下时最多列出几项已有的内容

_OPEN_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_CREATE_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


class Stop(Exception):
    """停下，什么都不写（或不再往下写）。消息直接给人看。"""


@dataclass(frozen=True)
class Item:
    rel: str      # 相对数据根目录，用 / 分隔
    kind: str     # "dir" 或 "file"
    mode: int
    note: str = ""


# ---------------------------------------------------------------- 计划

def plan(data_root: str) -> list[Item]:
    """要建的东西，上级排在下级前面，cloud.json 在最后。数据根目录本身不在里面。"""
    lib = library.locate(data_root)

    def rel(path: str) -> str:
        return os.path.relpath(path, lib.data_root).replace(os.sep, "/")

    items = [
        Item(db_connection.DB_DIR, "dir", db_connection.DIR_MODE),
        Item(DB_REL, "file", db_connection.FILE_MODE, "数据库，迁移到最新"),
        Item(f"{db_connection.DB_DIR}/backup", "dir", PRIVATE_MODE, "每天导出的库副本"),
    ]
    items += [Item(rel(p), "dir", m) for p, m in library.skeleton(lib)]
    items.append(Item(rel(output_layout.marker_path(lib.vault_root)), "file", library.MARKER_MODE, "报告新布局的标记"))
    items += [Item("users", "dir", PRIVATE_MODE, "留给第 2 步"), Item("tmp", "dir", PRIVATE_MODE, "处理中的临时文件")]
    items.append(Item(config.FILE_NAME, "file", CONFIG_MODE, "配置，不含钥匙"))
    return items


def contents(data_root: str, config_text: str) -> dict[str, bytes]:
    """要写的文件的内容（相对路径 → 字节）。数据库文件不在里面：它建成空的，由迁移填。"""
    lib = library.locate(data_root)
    marker = os.path.relpath(output_layout.marker_path(lib.vault_root), lib.data_root).replace(os.sep, "/")
    return {marker: library.marker_text().encode("utf-8"), config.FILE_NAME: config_text.encode("utf-8")}


def config_content(cfg: config.CloudConfig, worker: config.WorkerConfig) -> dict:
    """cloud.json 的内容：只有 config.FILE_KEYS 里的项，空的不写。"""
    data = {"domain": cfg.domain, "port": cfg.port, "model": cfg.model,
            "overall_model": worker.overall_model, "check_interval": cfg.check_interval,
            "max_items": worker.max_items}   # 转写项不写：Spark Cloud 暂不支持转写
    data = {k: v for k, v in data.items() if v not in ("", None)}
    assert set(data) <= set(config.FILE_KEYS)
    return data


def _check_values(cfg: config.CloudConfig, worker: config.WorkerConfig) -> None:
    """写进 cloud.json 之前先核对，免得 worker、api 起来才发现写错了。"""
    if not cfg.domain:
        raise config.ConfigError("缺对外域名：用 --domain 或环境变量 SPARK_CLOUD_DOMAIN 指定（写进 cloud.json）")
    for what, value in (("模型名", cfg.model), ("总结用的模型名", worker.overall_model)):
        if value and (len(value) > 200 or any(ch.isspace() or not ch.isprintable() for ch in value)):
            raise config.ConfigError(f"{what}写法不对：{value[:60]!r}")
    # 转写项不核对：Spark Cloud 暂不支持转写，run() 只提示一句「转写配置被忽略」


def asr_notice(worker: config.WorkerConfig, env=None) -> str:
    """给了转写项时的提示（只写项名，不写值）；没给返回空串。"""
    from cloud.processing import policy
    ignored = policy.asr_ignored_items(asr_api_base=worker.asr_api_base, asr_model=worker.asr_model,
                                       env=os.environ if env is None else env)
    return f"{policy.ASR_IGNORED_NOTICE}（{'、'.join(ignored)}）" if ignored else ""


# ---------------------------------------------------------------- 检查（只读）

@dataclass(frozen=True)
class RootState:
    exists: bool
    mode: Optional[int] = None


def inspect_root(data_root: str) -> RootState:
    """只读地检查数据根目录能不能用。不能用抛 Stop。"""
    try:
        st = os.lstat(data_root)
    except FileNotFoundError:
        parent = os.path.dirname(data_root)
        if not os.path.isdir(parent):
            raise Stop(f"数据根目录的上级目录不存在：{parent}（init 不建上级目录）") from None
        return RootState(exists=False)
    if stat.S_ISLNK(st.st_mode):
        raise Stop(f"数据根目录是符号链接，不用：{data_root}（请直接指定真实目录）")
    if not stat.S_ISDIR(st.st_mode):
        raise Stop(f"数据根目录已有同名的文件，不是目录：{data_root}")
    if st.st_uid != os.geteuid():
        raise Stop(f"数据根目录不归当前用户（属主 uid {st.st_uid}，当前 uid {os.geteuid()}）：请用属主的身份跑")
    existing = _existing_entries(data_root)
    if existing:
        shown = "、".join(existing[:SHOW_EXISTING]) + ("……" if len(existing) > SHOW_EXISTING else "")
        raise Stop(f"数据根目录里已有内容，不覆盖、不删除（共 {len(existing)} 项）：{shown}。"
                   f"请换一个空目录，或由你自己先处理掉这些内容")
    return RootState(exists=True, mode=stat.S_IMODE(st.st_mode))


def _existing_entries(where, dir_fd: Optional[int] = None) -> list[str]:
    """数据根目录里除了允许的 lost+found 目录以外的东西，按名字排好。"""
    names = sorted(os.listdir(where if dir_fd is None else dir_fd))
    out = []
    for name in names:
        if name in ALLOWED_EXISTING:
            st = os.stat(name if dir_fd is not None else os.path.join(where, name),
                         dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                continue
        out.append(name)
    return out


# ---------------------------------------------------------------- 写（--apply）

def _open_dir(name: str, dir_fd: Optional[int]) -> int:
    try:
        return os.open(name, _OPEN_DIR, dir_fd=dir_fd)
    except OSError as e:
        raise Stop(f"打不开目录 {name}（可能被换成了符号链接或别的东西）：{e.__class__.__name__}") from None


def _write_new(name: str, data: bytes, mode: int, dir_fd: int) -> tuple[int, int]:
    """独占地建一个新文件并写入。返回 (st_dev, st_ino)，给事后核对用。"""
    try:
        fd = os.open(name, _CREATE_FILE, mode, dir_fd=dir_fd)
    except FileExistsError:
        raise Stop(f"{name} 已经在了（检查之后有人放进来的），不覆盖") from None
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        st = os.fstat(fd)
        return st.st_dev, st.st_ino
    finally:
        os.close(fd)


def _fsync_dir(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


def apply(data_root: str, items: list[Item], files: dict[str, bytes], made: list[str]) -> None:
    """按计划建。files：文件的内容（相对路径 → 字节，见 contents()）；数据库文件建成空的，之后由迁移填。
    made：建好一项就记一项（相对路径），中途失败时调用方据此告诉人建到了哪里。"""
    parent_dir = os.path.dirname(data_root)
    try:   # 上级目录可以经过符号链接（如 macOS 的 /var）；数据根目录本身和它下面的都不跟链接
        parent_fd = os.open(parent_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as e:
        raise Stop(f"打不开数据根目录的上级目录：{e.__class__.__name__}") from None
    fds: dict[str, int] = {}
    old_umask = os.umask(0o077)   # 新建的目录属主总有 rwx，后面才能打开它再 fchmod 成计划值（umask 0477 也不会卡住）
    try:
        base = os.path.basename(data_root)
        try:
            os.mkdir(base, ROOT_MODE, dir_fd=parent_fd)
            made.append(".")
        except FileExistsError:
            pass
        root_fd = _open_dir(base, parent_fd)
        fds[""] = root_fd
        st = os.fstat(root_fd)
        if st.st_uid != os.geteuid():
            raise Stop("数据根目录不归当前用户")
        os.fchmod(root_fd, ROOT_MODE)   # 先收紧再查空：查完以后别的用户放不进东西
        existing = _existing_entries(None, dir_fd=root_fd)
        if existing:   # 预览和这里之间有人放了东西
            raise Stop(f"数据根目录里已有内容，不覆盖、不删除：{'、'.join(existing[:SHOW_EXISTING])}")
        for item in items:
            head, _, name = item.rel.rpartition("/")
            pfd = fds[head]
            if item.kind == "dir":
                try:
                    os.mkdir(name, item.mode, dir_fd=pfd)
                except FileExistsError:
                    raise Stop(f"{item.rel} 已经在了（检查之后有人放进来的），不覆盖") from None
                fd = _open_dir(name, pfd)
                fds[item.rel] = fd
                os.fchmod(fd, item.mode)     # mkdir 的权限会被 umask 削掉，这里定成计划里的值
            else:
                if item.rel == DB_REL:
                    data = b""
                elif item.rel in files:
                    data = files[item.rel]
                else:
                    raise Stop(f"内部错误：没有 {item.rel} 的内容")
                ident = _write_new(name, data, item.mode, pfd)
            made.append(item.rel)
            if item.rel == DB_REL:
                conn = db.open_db(data_root)   # 文件已由上一步独占地建好（0600）；这里只跑迁移
                conn.close()
                # open_db 按路径打开：核对它打开的就是刚才独占建的那个文件（数据根目录没被换掉）
                st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
                if (st.st_dev, st.st_ino) != ident:
                    raise Stop("数据库文件跟刚建的不是同一个（数据根目录在建的过程中被换掉了？）")
        for fd in fds.values():
            _fsync_dir(fd)
        _fsync_dir(parent_fd)
    finally:
        os.umask(old_umask)
        for fd in fds.values():
            os.close(fd)
        os.close(parent_fd)


def verify(data_root: str) -> list[str]:
    """建完核对：ensure() 不用补任何东西；公共库是分层的新布局。返回发现的问题。"""
    problems = []
    lib = library.locate(data_root)
    extra = library.ensure(lib)
    if extra:
        problems.append(f"公共库骨架还缺：{', '.join(extra)}（已由 ensure 补上）")
    if not layout.is_layered(lib.spark_dir):
        problems.append("公共库不是分层布局（core.layout.is_layered 为假）")
    if not output_layout.is_new_layout(lib.vault_root):
        problems.append("公共库没有报告新布局的标记（core.output_layout.is_new_layout 为假）")
    return problems


# ---------------------------------------------------------------- 命令

def _line(item: Item) -> str:
    kind = "目录" if item.kind == "dir" else "文件"
    path = item.rel + ("/" if item.kind == "dir" else "")
    return f"  {kind}  {item.mode:04o}  {path}" + (f"    {item.note}" if item.note else "")


def run(args, cfg: config.CloudConfig, out, err, env=None) -> int:
    where = "spark-cloud admin init"
    data_root = cfg.data_root
    try:
        worker = config.load_worker(cfg, args, env)
        _check_values(cfg, worker)
    except config.ConfigError as e:
        print(f"{where}：配置有误：{e}", file=err)
        return EXIT_USAGE
    notice = asr_notice(worker, env)
    if notice:
        print(f"{where}：{notice}", file=out)
    content = config_content(cfg, worker)
    text = json.dumps(content, ensure_ascii=False, indent=2) + "\n"
    items = plan(data_root)
    try:
        state = inspect_root(data_root)
    except Stop as e:
        print(f"{where}：停下了，什么都没写。{e}", file=err)
        return EXIT_FAIL
    except OSError as e:
        print(f"{where}：停下了，什么都没写。检查数据根目录时出错：{e.__class__.__name__}", file=err)
        return EXIT_FAIL

    apply_mode = bool(getattr(args, "apply", False))
    print(f"{where}：" + ("开始建" if apply_mode else "预览（什么都没写；加 --apply 才建）"), file=out)
    if state.exists:
        change = "" if state.mode == ROOT_MODE else f"，权限 {state.mode:04o} → {ROOT_MODE:04o}"
        print(f"数据根目录：{data_root}（已在，空的{change}）", file=out)
    else:
        print(f"数据根目录：{data_root}（不在，会新建，{ROOT_MODE:04o}）", file=out)
    print("要建的目录和文件：", file=out)
    for item in items:
        print(_line(item), file=out)
    print(f"{config.FILE_NAME} 的内容（钥匙不写在这里，放 worker 的环境变量）：", file=out)
    for line in text.rstrip("\n").splitlines():
        print(f"  {line}", file=out)
    if not cfg.model:
        print("提醒：没给模型名（--model），worker 起不来；之后可以在 cloud.json 里补 model。", file=out)
    if not apply_mode:
        return EXIT_OK

    made: list[str] = []
    try:
        apply(data_root, items, contents(data_root, text), made)
    except (Stop, OSError, RuntimeError, sqlite3.Error) as e:
        reason = str(e) if isinstance(e, Stop) else e.__class__.__name__
        print(f"{where}：停下了：{reason}", file=err)
        if made:
            print(f"已经建了 {len(made)} 项（没有回滚，也没有删除任何东西）：{'、'.join(made)}", file=err)
        else:
            print("什么都没写。", file=err)
        return EXIT_FAIL
    problems = verify(data_root)
    if problems:
        for p in problems:
            print(f"{where}：核对没过：{p}", file=err)
        return EXIT_FAIL
    print(f"已建好 {len(made)} 项。公共库：分层布局，报告新布局标记在。", file=out)
    return EXIT_OK
