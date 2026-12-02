"""spark-cloud 的运行配置（云端第 1 步方案第 2、6 节）。

来源的优先级：命令行 > 环境变量 > <数据根目录>/cloud.json > 默认值。

| 项 | 命令行 | 环境变量 | cloud.json | 默认值 |
|---|---|---|---|---|
| 数据根目录 | --data-root | SPARK_CLOUD_DATA | 不能写（文件本身就在这个目录里） | 无，必填 |
| 对外域名 | --domain | SPARK_CLOUD_DOMAIN | domain | 无，api 必填 |
| 接口端口 | --port | SPARK_CLOUD_PORT | port | 8780 |
| 模型名 | --model | SPARK_CLOUD_MODEL | model | 空（第 6 批再定） |
| 检查间隔（秒） | --check-interval | SPARK_CLOUD_CHECK_INTERVAL | check_interval | 3600 |

数据根目录没有默认值：云端不猜位置，也不落到 ~/.spark。
cloud.json 不放钥匙（方案第 7 节）。文件里出现不认识的项，报错。
接口只听 127.0.0.1（方案 5.1），所以这里没有监听地址这一项。

这个模块只用标准库。它不导入 core、apps、server。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

FILE_NAME = "cloud.json"
DEFAULT_PORT = 8780
DEFAULT_CHECK_INTERVAL = 3600
FILE_KEYS = ("domain", "port", "model", "check_interval")

ENV_DATA_ROOT = "SPARK_CLOUD_DATA"
ENV_DOMAIN = "SPARK_CLOUD_DOMAIN"
ENV_PORT = "SPARK_CLOUD_PORT"
ENV_MODEL = "SPARK_CLOUD_MODEL"
ENV_CHECK_INTERVAL = "SPARK_CLOUD_CHECK_INTERVAL"

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class ConfigError(ValueError):
    """配置缺项或写错了。错在哪一项、来自哪里，都在消息里。"""


@dataclass(frozen=True)
class CloudConfig:
    data_root: str = ""
    domain: str = ""
    port: int = DEFAULT_PORT
    model: str = ""
    check_interval: int = DEFAULT_CHECK_INTERVAL
    sources: dict = field(default_factory=dict, compare=False)   # 每一项来自哪里：cli / env / file / default


def _int(value, where: str, what: str) -> int:
    try:
        if isinstance(value, bool):
            raise ValueError
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{where}：{what}要是整数，收到 {value!r}") from None


def _port(value, where: str) -> int:
    n = _int(value, where, "端口")
    if not 1 <= n <= 65535:
        raise ConfigError(f"{where}：端口要在 1 到 65535 之间，收到 {n}")
    return n


def _interval(value, where: str) -> int:
    n = _int(value, where, "检查间隔（秒）")
    if n < 1:
        raise ConfigError(f"{where}：检查间隔要大于 0 秒，收到 {n}")
    return n


def _domain(value, where: str) -> str:
    text = value.strip().lower().rstrip(".") if isinstance(value, str) else ""
    labels = text.split(".")
    ok = len(labels) >= 2 and all(_LABEL.match(x) for x in labels) and not all(x.isdigit() for x in labels)
    if not ok:
        raise ConfigError(f"{where}：要写域名（如 spark.example.com），不带协议、端口、路径，也不能是 IP。收到 {value!r}")
    return text


def _text(value, where: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{where}：要是文字，收到 {value!r}")
    return value.strip()


def read_file(data_root: str) -> dict:
    """读 <数据根目录>/cloud.json。文件不存在返回 {}；写坏了报错。"""
    path = os.path.join(data_root, FILE_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"读不了 {path}：{e.__class__.__name__}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path}：最外层要是对象")
    unknown = sorted(set(data) - set(FILE_KEYS))
    if unknown:
        raise ConfigError(f"{path}：不认识的项 {', '.join(unknown)}（只认 {', '.join(FILE_KEYS)}）")
    return data


def load(args=None, env: Optional[Mapping[str, str]] = None, *, need_domain: bool = False) -> CloudConfig:
    """合成配置。args 是 argparse 的结果（可以是 None）；env 默认是 os.environ。

    缺数据根目录：一律报错。缺域名：need_domain 为真时报错。
    """
    env = os.environ if env is None else env

    def cli(name):
        v = getattr(args, name, None) if args is not None else None
        return v if v not in (None, "") else None

    def envv(name):
        v = env.get(name)
        return v if v not in (None, "") else None

    raw_root, root_src = cli("data_root"), "cli"
    if raw_root is None:
        raw_root, root_src = envv(ENV_DATA_ROOT), "env"
    if raw_root is None:
        raise ConfigError(f"缺数据根目录。用 --data-root 或环境变量 {ENV_DATA_ROOT} 指定（例如 /mnt/spark）")
    where = "命令行 --data-root" if root_src == "cli" else f"环境变量 {ENV_DATA_ROOT}"
    root = os.path.abspath(os.path.expanduser(_text(raw_root, where)))
    file = read_file(root)

    sources = {"data_root": root_src}

    def pick(key, env_name, default, convert):
        flag = "--" + key.replace("_", "-")
        for src, v, where in (("cli", cli(key), f"命令行 {flag}"),
                              ("env", envv(env_name), f"环境变量 {env_name}"),
                              ("file", file.get(key), f"{FILE_NAME} 的 {key}")):
            if v is not None and v != "":
                sources[key] = src
                return convert(v, where)
        sources[key] = "default"
        return default

    domain = pick("domain", ENV_DOMAIN, "", _domain)
    port = pick("port", ENV_PORT, DEFAULT_PORT, _port)
    model = pick("model", ENV_MODEL, "", _text)
    interval = pick("check_interval", ENV_CHECK_INTERVAL, DEFAULT_CHECK_INTERVAL, _interval)
    if need_domain and not domain:
        raise ConfigError(f"缺对外域名。用 --domain、环境变量 {ENV_DOMAIN}，或在 {os.path.join(root, FILE_NAME)} 里写 domain")
    return CloudConfig(data_root=root, domain=domain, port=port, model=model, check_interval=interval, sources=sources)
