"""spark-server 的运行配置（D5）。

来源的优先级：命令行 > 环境变量 > $SPARK_HOME/server.json（可以没有）> 默认值。
默认值就是 spark.py 一直以来的行为：只听 127.0.0.1:8760、加载全部 app、设备入口按设置页的开关、打开浏览器。

| 项 | 命令行 | 环境变量 | server.json |
|---|---|---|---|
| 监听地址 | --host | SPARK_HOST | host |
| 端口 | --port | SPARK_PORT | port |
| 设备入口 | --device-entry / --no-device-entry | SPARK_DEVICE_ENTRY（1/0、on/off、true/false） | device_entry |
| 插件 | --plugins a,b | SPARK_PLUGINS（逗号分隔） | plugins（列表） |
| 运行状态目录 | --spark-home | SPARK_HOME | 不能写（文件本身就在这个目录里） |
| 打开浏览器 | --no-browser | SPARK_NO_BROWSER（非空就不开，跟以前一样） | open_browser |

设备入口一项只是「允不允许起」：允许时照旧看设置页里 device_entry.enabled 开没开（core/api_v1/device.start）。
监听地址只接受本机地址：本机入口带着全部旧接口，决定 8 规定它只听 127.0.0.1。

这个模块只用标准库和 core.paths，读配置时不会把 app 或别的 core 模块导入进来：
--spark-home 要在它们导入之前生效。
"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass, field
from typing import Mapping, Optional

from core import paths as core_paths

FILE_NAME = "server.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8760
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
FILE_KEYS = ("host", "port", "device_entry", "plugins", "open_browser")

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


class ConfigError(ValueError):
    """配置写错了：错在哪一项、来自哪里，都在消息里。"""


@dataclass(frozen=True)
class ServerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    device_entry: bool = True
    plugins: Optional[tuple[str, ...]] = None   # None：默认那一份（spark_server/plugins.DEFAULT）
    spark_home: str = ""                        # 实际用的运行状态目录（已展开成绝对路径）
    open_browser: bool = True
    sources: dict = field(default_factory=dict, compare=False)   # 每一项来自哪里：cli / env / file / default


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="spark-server", description="启动 Spark 服务（网页、旧接口和 /api/v1/）")
    p.add_argument("--host", help=f"监听地址，只能是本机地址（默认 {DEFAULT_HOST}）")
    p.add_argument("--port", help=f"端口（默认 {DEFAULT_PORT}）")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--device-entry", dest="device_entry", action="store_const", const=True,
                   help="允许起设备入口（还要设置页里打开）")
    g.add_argument("--no-device-entry", dest="device_entry", action="store_const", const=False,
                   help="不起设备入口，不管设置页怎么设")
    p.add_argument("--plugins", help="要加载的插件，逗号分隔（默认全部）")
    p.add_argument("--spark-home", dest="spark_home", help="运行状态目录（默认 ~/.spark）")
    p.add_argument("--no-browser", dest="open_browser", action="store_const", const=False,
                   help="启动后不打开浏览器")
    return p


def _bool(raw, where: str) -> bool:
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise ConfigError(f"{where} 应该是开或关（1/0、on/off、true/false），现在是 {raw!r}")


def _port(raw, where: str) -> int:
    if isinstance(raw, bool):
        raise ConfigError(f"{where} 应该是端口号，现在是 {raw!r}")
    try:
        n = int(str(raw).strip())
    except ValueError:
        raise ConfigError(f"{where} 应该是端口号，现在是 {raw!r}") from None
    if not 0 < n < 65536:
        raise ConfigError(f"{where} 超出范围（1–65535）：{n}")
    return n


def _host(raw, where: str) -> str:
    h = str(raw).strip()
    if h not in LOOPBACK_HOSTS:
        raise ConfigError(f"{where} 只能是本机地址（{' / '.join(LOOPBACK_HOSTS)}），现在是 {raw!r}。"
                          "本机入口带着全部旧接口，只听本机（决定 8）；局域网走设备入口")
    return h


def _plugins(raw, where: str) -> tuple[str, ...]:
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        items = raw
    else:
        raise ConfigError(f"{where} 应该是插件名的列表，现在是 {raw!r}")
    return tuple(x.strip() for x in items if x.strip())


def read_file(path: str) -> dict:
    """读 server.json。没有这个文件返回 {}；写坏了、有不认识的项都报错（拼错的项不能悄悄不生效）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path} 读不出来：{e}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path} 应该是一个 JSON 对象")
    unknown = sorted(set(data) - set(FILE_KEYS))
    if unknown:
        raise ConfigError(f"{path} 里有不认识的项：{', '.join(unknown)}（认识的：{', '.join(FILE_KEYS)}）")
    return data


def load(argv: Optional[list[str]] = None, environ: Optional[Mapping[str, str]] = None) -> ServerConfig:
    """argv 不含程序名；None 时读 sys.argv[1:]。environ 默认是进程环境变量（只读，不改它）。"""
    env = os.environ if environ is None else environ
    args = _parser().parse_args(argv)
    sources: dict[str, str] = {}

    if args.spark_home:
        home, sources["spark_home"] = os.path.abspath(os.path.expanduser(args.spark_home)), "cli"
    else:
        home = core_paths.spark_home(env)
        sources["spark_home"] = "env" if env.get(core_paths.HOME_ENV) else "default"
    file_path = os.path.join(home, FILE_NAME)
    data = read_file(file_path)

    def pick(name: str, cli_value, env_name: str, convert, default):
        if cli_value is not None:
            sources[name] = "cli"
            return convert(cli_value, f"命令行 --{name.replace('_', '-')}")
        raw = env.get(env_name)
        if raw:
            sources[name] = "env"
            return convert(raw, f"环境变量 {env_name}")
        if name in data:
            sources[name] = "file"
            return convert(data[name], f"{file_path} 的 {name}")
        sources[name] = "default"
        return default

    host = pick("host", args.host, "SPARK_HOST", _host, DEFAULT_HOST)
    port = pick("port", args.port, "SPARK_PORT", _port, DEFAULT_PORT)
    device_entry = pick("device_entry", args.device_entry, "SPARK_DEVICE_ENTRY", _bool, True)
    plugins = pick("plugins", args.plugins, "SPARK_PLUGINS", _plugins, None)

    # 打开浏览器：SPARK_NO_BROWSER 跟以前一样，有值（哪怕是 0）就不开
    if args.open_browser is not None:
        open_browser, sources["open_browser"] = False, "cli"
    elif env.get("SPARK_NO_BROWSER"):
        open_browser, sources["open_browser"] = False, "env"
    elif "open_browser" in data:
        open_browser = _bool(data["open_browser"], f"{file_path} 的 open_browser")
        sources["open_browser"] = "file"
    else:
        open_browser, sources["open_browser"] = True, "default"

    return ServerConfig(host=host, port=port, device_entry=device_entry, plugins=plugins,
                        spark_home=home, open_browser=open_browser, sources=sources)
