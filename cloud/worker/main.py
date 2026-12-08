"""spark-cloud worker 的入口（云端第 1 步方案 2.3、7、8 节）。

- 配置：cloud/config.load 的模型名、检查间隔，load_worker 的总结模型、转写地址和模型、每次最多处理的条数。
- 钥匙：只从 worker 自己的环境变量读，不经过 core/keys 的钥匙文件。启动时 prepare() 一次性读进
  env_keys.WorkerKeys，随即从 os.environ 删掉，子进程继承不到；Linux 上还关掉进程转储（env_keys）。
  cloud/__main__.py 在读配置之前就调 prepare()，此前不起任何子进程。
- 预算（第 2 步第 8 批）：config.load_budget 读 cloud.json 的 budget_usd、budget_warn_percent；查用量用
  spend.UsageSource，拿的是同一把 OpenRouter 钥匙（policy 核对过的那份）。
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
from typing import Callable, Mapping, Optional

from cloud import config
from cloud.processing import policy as _policy
from cloud.worker import env_keys, scheduler, spend

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


add_options = config.add_worker_options


def prepare(env: Optional[Mapping[str, str]] = None, log: Optional[Callable[[str], None]] = None
            ) -> env_keys.WorkerKeys:
    """worker 一启动就调：Linux 上关掉进程转储，读出钥匙并从环境变量里删掉。"""
    env_keys.disable_dumping(log or _log)
    return env_keys.take(env)


def settings(cfg: config.CloudConfig, args=None, env: Optional[Mapping[str, str]] = None, *,
             keys: env_keys.WorkerKeys, log: Optional[Callable[[str], None]] = None) -> scheduler.Settings:
    """组处理用的配置。钥匙用 prepare() 读进内存的那份，不再看环境变量。
    配置写错抛 config.ConfigError，后端、地址、钥匙不合规抛 policy.PolicyError。
    给了转写项时提示一句（Spark Cloud 暂不支持转写，policy.build 忽略它们），只写项名，不写值。"""
    wcfg = config.load_worker(cfg, args, env)
    ignored = _policy.asr_ignored_items(asr_api_base=wcfg.asr_api_base, asr_model=wcfg.asr_model, env=keys.env())
    if ignored:
        (log or _log)(f"{_policy.ASR_IGNORED_NOTICE}（{'、'.join(ignored)}）")
    pol = _policy.build(model=cfg.model, overall_model=wcfg.overall_model, asr_api_base=wcfg.asr_api_base,
                        asr_model=wcfg.asr_model, env=keys.env())
    return scheduler.Settings(data_root=cfg.data_root, policy=pol, max_items=wcfg.max_items,
                              check_interval=cfg.check_interval, budget=config.load_budget(cfg.data_root),
                              usage=spend.UsageSource(pol.model.api_key),
                              trash_days=config.load_private(cfg, env).trash_days)


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def run(args, cfg: config.CloudConfig, env: Optional[Mapping[str, str]] = None, *,
        keys: Optional[env_keys.WorkerKeys] = None,
        stop: Optional[threading.Event] = None, install_signals: bool = True) -> int:
    """keys：prepare() 读出的钥匙。不给时在这里调 prepare()（直接调 run 的情形）。"""
    if keys is None:
        keys = prepare(env)
    try:
        st = settings(cfg, args, env, keys=keys)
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
    report_thread = None
    if not getattr(args, "once", False):
        from cloud.private import files, report_jobs
        cipher = report_jobs.load_cipher()
        if cipher is not None:
            from cloud.worker import workbench
            private = config.load_private(cfg, env)
            limits = files.Limits.from_mb(private.quota_mb, private.file_mb, private.max_entries,
                                          private.image_mb, private.pdf_mb, private.trash_days)
            report_thread = threading.Thread(
                name="private-reports", target=workbench.run,
                args=(cfg.data_root, cipher, cfg.model, limits, stop, _log), daemon=True,
            )
            report_thread.start()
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
    finally:
        if report_thread is not None:
            stop.set()
            report_thread.join(timeout=55)
    _log("worker 已退出")
    return EXIT_OK
