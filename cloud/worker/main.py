"""spark-cloud worker 的入口（云端第 1 步方案 2.3、7、8 节）。

- 配置：cloud/config.load 的模型名、检查间隔，load_worker 的总结模型、转写地址和模型、每次最多处理的条数。
- 钥匙：只从 worker 自己的环境变量读（policy.build），不经过 core/keys 的钥匙文件。
- 后端、地址、钥匙不合规：启动就拒，返回 2，一个请求都不发。
- --once：只跑一轮就退出（排查用）。不带时一轮接一轮，中间等检查间隔。
- SIGTERM、SIGINT：置停止标志，当前这一条做完或被打断后退出，返回 0。
- 日志写标准错误：时间、订阅名、条数。不写钥匙。
"""

from __future__ import annotations

import signal
import sys
import threading
import time
from typing import Mapping, Optional

from cloud import config
from cloud.processing import policy as _policy
from cloud.worker import scheduler

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


add_options = config.add_worker_options   # worker 和 admin subscription check 共用的几项


def settings(cfg: config.CloudConfig, args=None, env: Optional[Mapping[str, str]] = None) -> scheduler.Settings:
    """组处理用的配置。配置写错抛 config.ConfigError，后端、地址、钥匙不合规抛 policy.PolicyError。"""
    wcfg = config.load_worker(cfg, args, env)
    pol = _policy.build(model=cfg.model, overall_model=wcfg.overall_model, asr_api_base=wcfg.asr_api_base,
                        asr_model=wcfg.asr_model, env=env)
    return scheduler.Settings(data_root=cfg.data_root, policy=pol, max_items=wcfg.max_items,
                              check_interval=cfg.check_interval)


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def run(args, cfg: config.CloudConfig, env: Optional[Mapping[str, str]] = None, *,
        stop: Optional[threading.Event] = None, install_signals: bool = True) -> int:
    try:
        st = settings(cfg, args, env)
    except (config.ConfigError, _policy.PolicyError) as e:
        print(f"spark-cloud worker：配置有误：{e}", file=sys.stderr)
        return EXIT_USAGE
    stop = stop or threading.Event()
    if install_signals and threading.current_thread() is threading.main_thread():
        def on_signal(signum, frame):
            _log(f"收到信号 {signum}：当前这一条做完或被打断后退出")
            stop.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    worker = scheduler.Worker(st, stop=stop, log=_log)
    try:
        if getattr(args, "once", False):
            worker.run_once()
        else:
            _log(f"worker 开始：每 {st.check_interval} 秒检查一轮，每个订阅一次最多处理 {st.max_items} 条，"
                 f"转写{'已开' if st.policy.asr.enabled else '没开'}")
            worker.run_forever()
    except scheduler.Busy as e:
        print(f"spark-cloud worker：{e}", file=sys.stderr)
        return EXIT_FAIL
    except FileNotFoundError as e:
        print(f"spark-cloud worker：{e}", file=sys.stderr)
        return EXIT_FAIL
    _log("worker 已退出")
    return EXIT_OK
