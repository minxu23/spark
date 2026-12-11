"""spark-cloud workbench：私有工作台的后台进程（不监听端口）。

跟公共订阅的 worker 分开跑：这个进程读用户的 API 密钥、写用户的私有库；公共 worker 解析来路不明的网页，
两件事不放在同一个进程里。密钥文件只给这个单元和接口进程读（见 cloud/deploy/spark-workbench.service）。
没有密钥文件时返回 0 并说明原因：工作台没启用。
SIGTERM、SIGINT：置停止标志，当前这一条做完或被打断后退出。
"""

from __future__ import annotations

import signal
import sys
import threading
import time

EXIT_OK = 0


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def run(args, cfg, env=None, *, stop=None, install_signals=True) -> int:
    from cloud.workbench import runner

    stop = stop or threading.Event()
    if install_signals and threading.current_thread() is threading.main_thread():
        def on_signal(signum, frame):
            _log(f"收到信号 {signum}：当前这一条做完或被打断后退出")
            stop.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    if runner.start(cfg, env, stop, _log) is None:
        _log("没有读到私有工作台的密钥文件，工作台没启用")
        return EXIT_OK
    _log("workbench 已退出")
    return EXIT_OK
