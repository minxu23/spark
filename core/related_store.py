"""相关推荐存成文件：电脑给每一篇算好（core/related.py），写进笔记库的 Spark/.related.json。

点开头，Obsidian 里看不到；跟 Spark/.tags.json 一样由数据线和 GitHub 同步带到手机，手机只读，网页阅读器也只读它：

    {"version": 1,
     "docs": {"<主文件，相对 Spark/>": [{"p": "<推荐的那篇，相对 Spark/>", "r": "共同：a、b"}, …]}}

没有推荐的篇不写进去；键按字符排；一篇一行（GitHub 同步时改一篇只动一行）。内容跟磁盘上的一样就不写。

什么时候重算：refresh_async() 排一次后台重算。全库算一遍是一分多钟的纯 Python 计算，放在服务进程里会因为 GIL
拖慢所有请求，所以开一个子进程（python -m core.related_store --refresh <笔记库>）去算，子进程自己降低优先级。
- 最后一次叫之后等 DEBOUNCE_SECONDS 再开；两次开子进程至少隔 MIN_INTERVAL（服务起来后的第一次不受这条限制）。
- 同一时间最多一个子进程；算的途中或等的途中再叫，只排一轮后续。
- 开之前在服务进程里先比一个便宜的戳：Spark/ 下每个 .md 和 .manifest.json 的（路径、修改时间、大小）加上
  .tags.json 的修改时间；跟上次算成功时一样（文件也在）就不开。子进程正常退出（0）才记下戳。戳只放在内存里。
- 子进程失败：stderr 记一行，不记戳，不马上重试；下一次叫再试（照样受 MIN_INTERVAL 限制）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

from core import atomic, related, search_index, vault

NAME = ".related.json"
VERSION = 1
DEBOUNCE_SECONDS = 30.0    # 几件事前后脚发生（任务收尾、补标签、同步收进文件）只算一次
MIN_INTERVAL = 600.0       # 秒。两次开子进程至少隔这么久
READ_CHARS = related.BODY_CHARS * 2 + 32768   # 读正文时最多读这么多字符（文件头之外再留足 BODY_CHARS）


def path(root: str = "") -> str:
    return os.path.join(vault.spark_dir(root or vault.vault_root()), NAME)


def _empty() -> dict:
    return {"version": VERSION, "docs": {}}


def _body(root: str, rel: str) -> str:
    """一篇主文件去掉文件头的正文。读不出来当空。rel 相对 Spark/。"""
    try:
        with open(os.path.join(vault.spark_dir(root), *rel.split("/")), encoding="utf-8", errors="replace") as f:
            text = f.read(READ_CHARS)
    except OSError:
        return ""
    return search_index._frontmatter(text)[2]


def build(root: str = "") -> dict:
    """从笔记库现算一份（不写文件）。条目来自 core.tags.all_items，正文是条目主文件去掉文件头。"""
    from core import tags   # tags.update 会叫 refresh_async，这里晚一点 import，免得互相 import
    root = root or vault.vault_root()
    from core import layout
    items = [it for it in tags.all_items(root) if not layout.is_vault_rel(it["path"])]   # 保险箱不读
    for it in items:
        it["body"] = _body(root, it["path"])
    found = related.related_map(items)
    docs = {p: [{"p": r["path"], "r": r["reason"]} for r in found[p]] for p in sorted(found) if found[p]}
    return {"version": VERSION, "docs": docs}


def dumps(data: dict) -> str:
    """写到磁盘上的文本：合法 JSON，键按字符排，docs 里一篇一行。"""
    docs = data.get("docs") or {}
    lines = [json.dumps(k, ensure_ascii=False) + ":" + json.dumps(docs[k], ensure_ascii=False, sort_keys=True,
                                                                     separators=(",", ":"))
             for k in sorted(docs)]
    return '{"docs":{' + ("\n" + ",\n".join(lines) + "\n" if lines else "") + '},"version":%d}\n' % VERSION


def parse(text: str) -> dict:
    """宽容地读：不是合法 JSON、顶层不是对象、版本号不是 1：空的。单项类型不对的丢掉。"""
    try:
        data = json.loads(text)
    except ValueError:
        return _empty()
    if not isinstance(data, dict) or data.get("version") != VERSION or type(data.get("version")) is not int:
        return _empty()
    docs = data.get("docs")
    out = _empty()
    if not isinstance(docs, dict):
        return out
    for key, recs in docs.items():
        if not isinstance(key, str) or not isinstance(recs, list):
            continue
        good = [{"p": r["p"], "r": r["r"] if isinstance(r.get("r"), str) else ""}
                for r in recs if isinstance(r, dict) and isinstance(r.get("p"), str) and r["p"]]
        if good:
            out["docs"][key] = good
    return out


def load(root: str = "") -> dict:
    """读 Spark/.related.json。没有、读不出来、坏了：{"version": 1, "docs": {}}。从不抛错。"""
    try:
        with open(path(root), encoding="utf-8") as f:
            return parse(f.read())
    except (OSError, UnicodeDecodeError, ValueError):
        return _empty()


def refresh(root: str = "") -> bool:
    """现算一份，跟磁盘上的不一样才原子写回。返回写没写。笔记库里没有 Spark/ 时什么都不做。"""
    root = root or vault.vault_root()
    if not os.path.isdir(vault.spark_dir(root)):
        return False
    data = build(root)
    text = dumps(data)
    p = path(root)
    old = None
    try:
        with open(p, encoding="utf-8") as f:
            old = f.read()
    except (OSError, UnicodeDecodeError):
        pass
    if old == text:
        return False
    if not data["docs"] and old and parse(old)["docs"]:
        # 一条都没算出来、而现有的文件里有内容：多半是笔记库一时读不全（盘没挂好、正在搬）。
        # 不拿空的盖掉好的，等下一次算出东西再写
        return False
    atomic.write_text(p, text)
    return True


# ---------------------------------------------------------------- 后台重算

def stamp(root: str) -> tuple:
    """便宜的戳：Spark/ 下（不进点开头的文件夹）每个 .md 和 .manifest.json 的（路径、修改时间、大小、inode），
    加上 .tags.json 的修改时间。只 stat，不读文件。"""
    from core import tags
    spark = vault.spark_dir(root)
    rows = []
    from core import layout
    for dirpath, dirnames, filenames in os.walk(spark):
        # 点开头的不进；保险箱（Spark/保险箱/）不进（docs/方案-保险箱.md §6）
        dirnames[:] = [d for d in dirnames if not d.startswith(".")
                       and not (dirpath == spark and layout.is_vault_rel(d))]
        for name in filenames:
            if not (name == ".manifest.json" or (name.endswith(".md") and not name.startswith("."))):
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rows.append((os.path.relpath(full, spark), st.st_mtime_ns, st.st_size, st.st_ino))
    try:
        tags_mtime = os.stat(tags.path(root)).st_mtime_ns
    except OSError:
        tags_mtime = 0
    return (tags_mtime, tuple(sorted(rows)))


def _log(msg: str) -> None:
    try:
        print(msg, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001
        pass


_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 仓库根目录：子进程在这里跑 -m core.related_store


def spawn_child(root: str) -> subprocess.Popen:
    """开算的子进程。笔记库位置用参数传过去，不靠环境变量；不继承服务的文件描述符（监听的端口），不读 stdin。"""
    return subprocess.Popen([sys.executable, "-m", "core.related_store", "--refresh", root], cwd=_REPO,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, close_fds=True)


def _start_timer(delay: float, fn: Callable[[], None]):
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.name = "spark-related-refresh"
    t.start()
    return t


def _mtime(p: str) -> int:
    try:
        return os.stat(p).st_mtime_ns
    except OSError:
        return 0


def _sync_after_write() -> None:
    """推荐文件重写之后排一次自动同步。任务收尾排的那次同步在 60 秒后，重算要 30 秒后才开、再算一分多钟，
    赶不上；不补这一下，新推荐要等下一个任务才到手机。不会转圈：同步不触发重算。"""
    from core import github_sync   # 晚一点 import：github_sync 也 import 这个模块
    github_sync.schedule_sync()


def _watch(proc, done: Callable[[int], None]) -> None:
    """在一个后台线程里等子进程退出（顺带收掉它，不留僵尸），再叫 done(退出码)。调用方不等。"""
    def run():
        try:
            rc = proc.wait()
        except Exception:  # noqa: BLE001
            rc = -1
        done(rc)
    threading.Thread(target=run, daemon=True, name="spark-related-child").start()


_STARTING = object()   # 正在取戳、准备开子进程


class Scheduler:
    """refresh_async 背后的排程。时钟、开子进程、定时器、等子进程都可以换掉（测试用假的）。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, spawn: Callable[[str], object] = None,
                 timer: Callable = _start_timer, watch: Callable = _watch, debounce: float = DEBOUNCE_SECONDS,
                 interval: float = MIN_INTERVAL, written: Callable[[], None] = _sync_after_write):
        self.clock, self.timer_fn, self.watch = clock, timer, watch
        self.spawn = spawn or (lambda root: spawn_child(root))
        self.debounce, self.interval = debounce, interval
        self.written = written            # 子进程把文件重写了之后叫一下
        self.proc_mtime = 0               # 开子进程前推荐文件的修改时间，用来看它写没写
        self.lock = threading.Lock()
        self.pending: list[str] = []      # 等着算的笔记库（去重，按先后）
        self.last_trigger: Optional[float] = None
        self.last_start: Optional[float] = None   # 上次开子进程的时刻；None：服务起来后还没开过
        self.timer = None
        self.proc = None
        self.proc_root = ""
        self.proc_stamp: Optional[tuple] = None
        self.stamps: dict[str, tuple] = {}         # 笔记库 → 上次算成功时的戳

    def trigger(self, root: str) -> None:
        with self.lock:
            if root not in self.pending:
                self.pending.append(root)
            self.last_trigger = self.clock()
            self._arm()

    def _due(self) -> float:
        at = (self.last_trigger or 0.0) + self.debounce
        if self.last_start is not None:
            at = max(at, self.last_start + self.interval)
        return at

    def _arm(self) -> None:
        """（持锁）有等着的、没有子进程在跑：把定时器定到该开的时刻。子进程在跑时什么都不做，退出时再定。"""
        if not self.pending or self.proc is not None:
            return
        if self.timer is not None:
            self.timer.cancel()
        self.timer = self.timer_fn(max(0.0, self._due() - self.clock()), self._fire)

    def _fire(self) -> None:
        with self.lock:
            self.timer = None
            if self.proc is not None or not self.pending:
                return
            if self.clock() < self._due():   # 等的途中又叫过：还没到点
                self._arm()
                return
            self.proc = _STARTING   # 取戳要走一遍 Spark/：不持锁做，这期间别处叫只记一笔，不另开
        chosen = None
        while chosen is None:
            with self.lock:
                if not self.pending:
                    break
                root = self.pending.pop(0)
            try:
                if not os.path.isdir(root):
                    continue
                s = stamp(root)
                if self.stamps.get(root) == s and os.path.exists(path(root)):
                    continue
                chosen = (self.spawn(root), root, s)
            except Exception as e:  # noqa: BLE001  开不起来：记一行，等下一次叫
                _log(f"相关推荐没开始重算：{e}")
        with self.lock:
            if chosen is None:
                self.proc = None
                self._arm()   # 取戳的途中又叫过
                return
            self.proc, self.proc_root, self.proc_stamp = chosen
            self.proc_mtime = _mtime(path(self.proc_root))
            self.last_start = self.clock()
            self.watch(self.proc, self._done)

    def _done(self, rc: int) -> None:
        with self.lock:
            root, s = self.proc_root, self.proc_stamp
            self.proc, self.proc_root, self.proc_stamp = None, "", None
            wrote = rc == 0 and _mtime(path(root)) != self.proc_mtime
            if rc == 0:
                self.stamps[root] = s
            else:
                _log(f"相关推荐重算失败（子进程退出码 {rc}），等下一次再试")
            self._arm()   # 算的途中又叫过：排一轮后续（照样受 MIN_INTERVAL 限制）
        if wrote:
            try:
                self.written()
            except Exception as e:  # noqa: BLE001  排不上同步不算重算失败
                _log(f"相关推荐写好了，但没排上同步：{e}")


_SCHEDULER = Scheduler()


def refresh_async(root: str = "") -> None:
    """排一次后台重算（子进程），调用方不等，也不会因为它出错。笔记库位置在叫的这一刻定下。"""
    try:
        _SCHEDULER.trigger(root or vault.vault_root())
    except Exception as e:  # noqa: BLE001  排不上不能影响叫它的任务
        _log(f"相关推荐没排上重算：{e}")


REAL_REFRESH_ASYNC = refresh_async   # 测试默认把 refresh_async 换成空的（根目录 conftest.py），测它的用例从这里拿回真的


# ---------------------------------------------------------------- 子进程入口

def main(argv: Optional[list[str]] = None) -> int:
    """python -m core.related_store --refresh <笔记库根目录>：降低优先级，现算，变了就原子写。
    退出码：0 成功（写没写都算），1 算或写的时候出错，2 参数不对或笔记库不在。"""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] != "--refresh" or not args[1]:
        _log("用法：python -m core.related_store --refresh <笔记库根目录>")
        return 2
    root = os.path.abspath(args[1])
    if not os.path.isdir(root):
        _log(f"相关推荐：笔记库不在：{root}")
        return 2
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass
    try:
        refresh(root)
    except Exception as e:  # noqa: BLE001
        _log(f"相关推荐重算失败：{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
