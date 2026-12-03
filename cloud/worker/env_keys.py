"""worker 进程的钥匙卫生（云端第 1 步方案 7.2 节）。

- take(env)：启动时一次性读出两把钥匙（SPARK_CLOUD_OPENROUTER_API_KEY、SPARK_CLOUD_ASR_API_KEY），
  存进 WorkerKeys，然后从 os.environ 里删掉这两个变量（os.environ.pop 同时调 unsetenv，
  os.environb 跟它共用一份数据）。之后 subprocess、os.system、os.posix_spawn 起的子进程
  （ffmpeg、yt-dlp 这类）都继承不到。调用方给了 env 字典时从它读，也从它删；os.environ 一律删。
  要在起任何子进程之前调：cloud/__main__.py 在读配置之前就调了。
- disable_dumping()：Linux 上调 prctl(PR_SET_DUMPABLE, 0)。效果：同一个系统用户的别的进程读不了
  /proc/<pid>/environ、/proc/<pid>/mem，也 ptrace 不上，进程崩了不写 core 文件。
  unsetenv 只改 C 库的 environ 表，/proc/<pid>/environ 读的是进程启动时的原始内存，删不掉，
  所以这一道要另外加。子进程 exec 后恢复成可转储，但子进程的环境里已经没有钥匙。
  非 Linux 什么都不做。调用失败只记一行日志，不带细节，worker 照常启动。
- WorkerKeys 的 repr、str 不带钥匙，不能 pickle。
"""

from __future__ import annotations

import os
import sys
from typing import Callable, Mapping, MutableMapping, Optional

from cloud.processing import policy as _policy

KEY_NAMES = (_policy.ENV_OPENROUTER_KEY, _policy.ENV_ASR_KEY)

PR_SET_DUMPABLE = 4   # <linux/prctl.h>


class WorkerKeys:
    """进程内的两把钥匙。没配的是空字符串（缺不缺由 policy.build 判断、报错）。"""

    __slots__ = ("_openrouter", "_asr")

    def __init__(self, openrouter: str = "", asr: str = ""):
        object.__setattr__(self, "_openrouter", openrouter or "")
        object.__setattr__(self, "_asr", asr or "")

    def __setattr__(self, name, value):
        raise AttributeError("WorkerKeys 不能改")

    def __repr__(self) -> str:
        def mark(v: str) -> str:
            return "已配" if v else "没配"
        return f"WorkerKeys(openrouter={mark(self._openrouter)}, asr={mark(self._asr)})"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("WorkerKeys 不能序列化")

    def env(self) -> dict:
        """交给 policy.build 的 env 参数。只在组配置那一下用，不要存起来。"""
        return {_policy.ENV_OPENROUTER_KEY: self._openrouter, _policy.ENV_ASR_KEY: self._asr}


def take(env: Optional[Mapping[str, str]] = None) -> WorkerKeys:
    """读出两把钥匙，再从 os.environ（和给了的 env 字典）里删掉这两个变量。"""
    src = os.environ if env is None else env
    values = {name: (src.get(name) or "") for name in KEY_NAMES}
    for name in KEY_NAMES:
        os.environ.pop(name, None)
        if env is not None and isinstance(env, MutableMapping):
            env.pop(name, None)
    return WorkerKeys(openrouter=values[_policy.ENV_OPENROUTER_KEY], asr=values[_policy.ENV_ASR_KEY])


def _load_libc():
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.prctl
    fn.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    fn.restype = ctypes.c_int
    return libc


def _current_platform() -> str:
    return sys.platform


def disable_dumping(log: Optional[Callable[[str], None]] = None, *, platform: Optional[str] = None,
                    load_libc: Optional[Callable[[], object]] = None) -> Optional[bool]:
    """Linux：prctl(PR_SET_DUMPABLE, 0)，成功返回 True，失败记一行日志返回 False。非 Linux 返回 None。"""
    if not (platform or _current_platform()).startswith("linux"):
        return None
    try:
        rc = (load_libc or _load_libc)().prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except Exception:  # noqa: BLE001  拿不到 libc 或没有 prctl：不让 worker 起不来
        rc = -1
    if rc != 0:
        if log:
            log("没能关掉进程转储（prctl PR_SET_DUMPABLE），继续启动")
        return False
    return True
