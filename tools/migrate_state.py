"""把运行状态从仓库里搬到 SPARK_HOME（B9，core/paths.py）。

    python3 tools/migrate_state.py            # 只预览：列出要搬什么、从哪到哪、多大，不写任何东西（默认）
    python3 tools/migrate_state.py --apply    # 照预览搬
    服务不在 8760 端口（也没设 SPARK_PORT）时，两条命令都带 --port <端口>：
    不带的话工具问错端口，会以为服务没开着。

搬的东西（core/paths.STATES）：
- 订阅列表         apps/summit2md/subscriptions.json            -> $SPARK_HOME/subscriptions.json
- 待续跑的会议计划 apps/summit2md/.state/pending_meetings.json  -> $SPARK_HOME/state/pending_meetings.json
- 笔记洞察的缓存   apps/notes2insight/.cache/（整个目录）       -> $SPARK_HOME/cache/notes2insight/
  缓存也搬：里面除了能重算的索引和摘要卡，还有检索记录 search_history.json，搬过去不丢。

--apply 做的事（按顺序；哪一步停下，再跑一遍都能接着做完，做完了再跑什么都不改）：
1. 问正在跑的 Spark 服务（127.0.0.1:8760，或 SPARK_PORT，或 --port）的 /api/activity：有任务、在同步、手机任务在跑就不动手。
   服务开着但回答里没有 spark_home（还是 B9 之前的老代码），或者跟本工具的 SPARK_HOME 不一样，也不动手：
   老代码只认旧位置，搬走以后它还会往旧位置写。服务没开着可以搬。
   --skip-activity-check 跳过这一步，只给测试用。
2. 新位置已经有了、内容又跟旧的不同的，整个不动手（Refused）：那份新文件不知道是谁写的
   （别的副本、worktree 里起的服务，或者上次拷完以后旧文件又改过），不拿它当准，也不盖掉它。
   先把新位置的文件挪开，再预览、再 --apply。
3. 把要搬的旧文件整份拷进快照目录 $SPARK_HOME/migrate-snapshots/state-<时间>/，打印出快照在哪。
4. 每一项拿着这个状态的锁（core/paths.state_lock；订阅列表和会议计划的写入方也拿它）：
   - 新位置还没有：先拷到新位置旁边的临时名（<新位置>.migrating），再改名成新位置（一步到位，不会有半份）；
     拷完逐字节核对新旧一致。不一致就把这份新拷贝改名成 <新位置>.migrate-failed-<时间> 留着、报错，
     旧位置照旧用，再跑一遍；
   - 新位置已经有了、内容跟旧的一样（上次拷完还没改名就停了）：不再拷，直接下一步；
   - 新位置已经有了、内容不同：不改名旧文件，拒绝（同第 2 步，锁里再查一次）；
   - 最后把旧文件改名成 <旧名>.migrated（已经有了就加时间：<旧名>.migrated-<时间>）。不删任何东西。
程序里选位置的规则（core/paths.resolve）：旧位置有就用旧位置，没有才用新位置。
所以旧文件改名那一刻起程序才转去用新位置；在那之前一直用旧位置。任何时候不会两边都写。

中途停下了怎么办：
- 拷到一半停下：只留下 <新位置>.migrating，程序照旧用旧位置；再跑一遍会去掉它重拷。
- 拷完、还没改名就停下：程序照旧用旧位置。旧文件没再改过，再跑一遍只改名；
  旧文件改过了，再跑会拒绝（新旧内容不同）：这时新位置那份是过时的拷贝，把它挪开（或删掉）再跑。

迁移前：确认这次改动已经提交、Spark 服务按端口重启过（跑的是新代码）；没有任务在跑。
"""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import paths  # noqa: E402

SERVER_PORT = int(os.environ.get("SPARK_PORT") or 8760)   # 同 spark.py：SPARK_PORT 能改端口
TMP_SUFFIX = ".migrating"
SNAPSHOT_DIR = "migrate-snapshots"
LABELS = {"subscriptions": "订阅列表", "pending_meetings": "待续跑的会议计划", "notes2insight_cache": "笔记洞察的缓存"}


class Refused(RuntimeError):
    """不能动手（有任务在跑、服务是老代码、另一个迁移在跑、新位置已有不同的内容……）。这一项没有动。"""


class MigrateError(RuntimeError):
    """动手到一半出了问题。旧位置仍在用，再跑一遍。"""


@dataclass
class Item:
    name: str
    old: str
    new: str
    old_exists: bool
    new_exists: bool
    size: int

    @property
    def action(self) -> str:
        if not self.old_exists:
            return "none"
        return "rename_only" if self.new_exists else "copy"

    def describe(self) -> str:
        label = LABELS.get(self.name, self.name)
        if self.action == "none":
            where = "已在新位置" if self.new_exists else "两边都没有"
            return f"- {label}：不用搬（{where}）  {self.new}"
        head = f"- {label}：{self.old}\n    -> {self.new}  （{_human(self.size)}）"
        if self.action == "rename_only":
            if same_content(self.old, self.new):
                return head + "\n    新位置已经有一样的内容（上次拷完没改名）：不再拷，旧的改名成 *.migrated 保留"
            return head + (f"\n    新位置已经有了（{_human(_size(self.new))}），内容跟旧的不同：--apply 会拒绝。"
                           "\n    那份不知道是谁写的（别的副本、worktree 里的服务，或上次拷完后旧文件又改过），"
                           "先把它挪开再预览")
        return head + "\n    拷到新位置、核对一致，旧的改名成 *.migrated 保留"


def _human(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _size(path: str) -> int:
    if os.path.isdir(path):
        total = 0
        for base, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(base, f))
                except OSError:
                    pass
        return total
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def plan(names: Optional[list[str]] = None) -> list[Item]:
    """只读：每个状态现在在哪、要做什么。"""
    items = []
    for name in names or list(paths.STATES):
        old, new = paths.legacy_path(name), paths.new_path(name)
        old_exists = os.path.lexists(old)
        items.append(Item(name, old, new, old_exists, os.path.lexists(new), _size(old) if old_exists else 0))
    return items


def preview_text(items: list[Item]) -> str:
    lines = [f"SPARK_HOME：{paths.spark_home()}", ""]
    lines += [it.describe() for it in items]
    todo = [it for it in items if it.action != "none"]
    lines.append("")
    if todo:
        lines.append(f"要搬 {len(todo)} 项。这是预览，什么都没写。确认后加 --apply；动手前会先打快照。")
    else:
        lines.append("没有要搬的。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 第 1 步：有没有任务在跑

def fetch_activity(port: int = SERVER_PORT) -> Optional[dict]:
    """问本机 Spark 服务的 /api/activity。服务没开（连不上）返回 None；别的错误照抛。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/activity", timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return None
        raise


def check_activity(fetch: Callable[[], Optional[dict]], port: int = SERVER_PORT) -> str:
    """能动手返回一句说明；不能动手抛 Refused。port 只用在提示里。"""
    port_hint = f"（查的是 127.0.0.1:{port}；服务在别的端口要带 --port）"
    try:
        data = fetch()
    except Exception as e:   # noqa: BLE001  确认不了就不动手
        raise Refused(f"问不到 Spark 服务的 /api/activity（{type(e).__name__}: {e}），"
                      f"确认不了有没有任务在跑{port_hint}") from e
    if data is None:
        return f"Spark 服务没开着{port_hint}"
    if not isinstance(data, dict):
        raise Refused(f"/api/activity 回答的格式不对，确认不了有没有任务在跑{port_hint}")
    jobs = data.get("jobs")
    if type(jobs) is not int or jobs > 0:   # True/False 也是 int 的子类，不认
        raise Refused(f"Spark 服务上有 {jobs} 个任务在跑，等它们跑完再迁移")
    if data.get("syncing") or data.get("phone_tasks"):
        raise Refused("Spark 服务正在同步或在跑手机任务，等它完再迁移")
    home = data.get("spark_home")
    if not home:
        raise Refused("Spark 服务还是 B9 之前的代码（/api/activity 里没有 spark_home）：先按端口重启服务再迁移")
    if os.path.realpath(home) != os.path.realpath(paths.spark_home()):
        raise Refused(f"Spark 服务用的 SPARK_HOME 是 {home}，本工具是 {paths.spark_home()}，两边要一样")
    return "Spark 服务开着，没有任务在跑"


# ---------------------------------------------------------------- 第 2 步：快照

def snapshot(items: list[Item], now: Optional[float] = None) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    base = os.path.join(paths.spark_home(), SNAPSHOT_DIR, f"state-{stamp}")
    folder, n = base, 1
    while os.path.lexists(folder):
        n += 1
        folder = f"{base}-{n}"
    os.makedirs(folder)
    for it in items:
        rel = paths.STATES[it.name][0]
        dst = os.path.join(folder, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(it.old):
            shutil.copytree(it.old, dst, symlinks=True)
        else:
            shutil.copy2(it.old, dst)
        if not same_content(it.old, dst):
            raise MigrateError(f"快照和原文件对不上：{dst}")
    return folder


# ---------------------------------------------------------------- 第 3 步：拷贝、核对、改名

def same_content(a: str, b: str) -> bool:
    """逐字节比：文件比内容；目录比文件清单和每个文件的内容。"""
    if os.path.isdir(a) != os.path.isdir(b):
        return False
    if not os.path.isdir(a):
        return os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)
    for base, dirs, files in os.walk(a):
        rel = os.path.relpath(base, a)
        other = os.path.normpath(os.path.join(b, rel))
        if not os.path.isdir(other):
            return False
        if sorted(dirs) != sorted(d for d in os.listdir(other) if os.path.isdir(os.path.join(other, d))):
            return False
        if sorted(files) != sorted(f for f in os.listdir(other) if not os.path.isdir(os.path.join(other, f))):
            return False
        for f in files:
            if not filecmp.cmp(os.path.join(base, f), os.path.join(other, f), shallow=False):
                return False
    return True


def _remove_own(path: str) -> None:
    """去掉本工具自己的临时名（<新位置>.migrating）。只用在这种路径上。"""
    assert path.endswith(TMP_SUFFIX), path
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def _copy_into_place(old: str, new: str) -> None:
    """拷到 <新位置>.migrating，再一步改名成新位置：新位置要么没有，要么是完整的一份。"""
    tmp = new + TMP_SUFFIX
    _remove_own(tmp)            # 上次拷到一半停下留下的
    os.makedirs(os.path.dirname(new), exist_ok=True)
    if os.path.isdir(old):
        shutil.copytree(old, tmp, symlinks=True)
    else:
        shutil.copy2(old, tmp)
    if os.path.lexists(new):    # 拿着锁查过没有；这里再查一次，绝不盖掉已有的新位置
        _remove_own(tmp)
        raise MigrateError(f"新位置刚刚出现了：{new}，没有覆盖它，再跑一遍")
    os.rename(tmp, new)


def _free_name(target: str, now: Optional[float], always_stamp: bool = False) -> str:
    """target 被占了（或 always_stamp）就加时间，再占了加 -2、-3……"""
    if always_stamp or os.path.lexists(target):
        target = f"{target}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}"
        n, base = 1, target
        while os.path.lexists(target):
            n += 1
            target = f"{base}-{n}"
    return target


def _retire_old(old: str, now: Optional[float] = None) -> str:
    target = _free_name(old + paths.MIGRATED_SUFFIX, now)
    os.rename(old, target)
    return target


def _keep_failed(new: str, now: Optional[float] = None) -> str:
    """核对没过的新拷贝：不删，改名成 <新位置>.migrate-failed-<时间> 留着。"""
    target = _free_name(new + ".migrate-failed", now, always_stamp=True)
    os.rename(new, target)
    return target


def _conflict(label: str, new: str) -> Refused:
    return Refused(f"{label}：新位置 {new} 已经有了，内容跟旧的不同。不知道它是谁写的，没有盖掉它，也没有改名旧文件。"
                   f"先把它挪开（上次拷完后旧文件又改过的话，它是过时的拷贝），再预览、再 --apply")


def migrate_one(name: str, now: Optional[float] = None) -> str:
    """搬一项（调用方已经拿着这个状态的锁）。返回一句结果。"""
    old, new = paths.legacy_path(name), paths.new_path(name)
    label = LABELS.get(name, name)
    if not os.path.lexists(old):
        return f"{label}：不用搬"
    if os.path.lexists(new):
        if not same_content(old, new):
            raise _conflict(label, new)
        note = "新位置已经有一样的内容（上次拷完没改名），不再拷"
    else:
        _copy_into_place(old, new)
        if not same_content(old, new):
            kept = _keep_failed(new, now)
            raise MigrateError(f"{label}：拷过去的和原文件对不上（搬的时候被改了？）。新拷贝改名留在 {kept}，"
                               f"旧位置照旧用，再跑一遍")
        note = "拷到新位置，核对一致"
    retired = _retire_old(old, now)
    return f"{label}：{note}；旧的改名成 {retired}"


def apply(*, fetch: Optional[Callable[[], Optional[dict]]] = None, skip_activity_check: bool = False,
          now: Optional[float] = None, out: Callable[[str], None] = print, port: int = SERVER_PORT) -> dict:
    items = [it for it in plan() if it.action != "none"]
    if not items:
        out("没有要搬的。")
        return {"snapshot": None, "results": []}
    if skip_activity_check:
        out("跳过了 /api/activity 检查（只给测试用）")
    else:
        out(check_activity(fetch or fetch_activity, port))
    with paths.state_lock("migrate", blocking=False) as got:
        if not got:
            raise Refused("另一个迁移正在跑")
        items = [it for it in plan() if it.action != "none"]   # 拿到锁以后重看一遍
        if not items:
            out("没有要搬的。")
            return {"snapshot": None, "results": []}
        for it in items:   # 新位置已有不同内容的：打快照之前就拒绝，什么都不动
            if it.action == "rename_only" and not same_content(it.old, it.new):
                raise _conflict(LABELS.get(it.name, it.name), it.new)
        folder = snapshot(items, now)
        out(f"快照：{folder}")
        results = []
        for it in items:
            with paths.state_lock(it.name):
                results.append(migrate_one(it.name, now))
            out(results[-1])
    return {"snapshot": folder, "results": results}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="把运行状态从仓库搬到 SPARK_HOME（默认只预览）")
    ap.add_argument("--apply", action="store_true", help="照预览搬（先打快照）")
    ap.add_argument("--port", type=int, default=SERVER_PORT, help="Spark 服务的端口（查 /api/activity）")
    ap.add_argument("--skip-activity-check", action="store_true", help="不查 /api/activity（只给测试用）")
    args = ap.parse_args(argv)
    if not args.apply:
        print(preview_text(plan()))
        return 0
    try:
        apply(fetch=lambda: fetch_activity(args.port), skip_activity_check=args.skip_activity_check, port=args.port)
    except Refused as e:
        print(f"没有动手：{e}", file=sys.stderr)
        return 2
    except (MigrateError, OSError) as e:
        print(f"停下了：{e}。旧位置仍在用，再跑一遍会接着做完", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
