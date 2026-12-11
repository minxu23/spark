"""spark-cloud 的运行配置（云端第 1 步方案第 2、6 节）。

来源的优先级：命令行 > 环境变量 > <数据根目录>/cloud.json > 默认值。

| 项 | 命令行 | 环境变量 | cloud.json | 默认值 |
|---|---|---|---|---|
| 数据根目录 | --data-root | SPARK_CLOUD_DATA | 不能写（文件本身就在这个目录里） | 无，必填 |
| 对外域名 | --domain | SPARK_CLOUD_DOMAIN | domain | 无，api 必填 |
| 旧域名（别名） | 无 | SPARK_CLOUD_DOMAIN_ALIASES（空格分隔） | 不能写 | 空 |
| 接口端口 | --port | SPARK_CLOUD_PORT | port | 8780 |
| 模型名 | --model | SPARK_CLOUD_MODEL | model | 空（第 6 批再定） |
| 检查间隔（秒） | --check-interval | SPARK_CLOUD_CHECK_INTERVAL | check_interval | 3600 |

处理进程（worker）另有几项，由 load_worker 读，优先级同上（第 6 批）：

| 项 | 命令行 | 环境变量 | cloud.json | 默认值 |
|---|---|---|---|---|
| 总结用的模型 | --overall-model | SPARK_CLOUD_OVERALL_MODEL | overall_model | 空（跟逐条的同一个） |
| 转写 API 地址 | --asr-api-base | SPARK_CLOUD_ASR_API_BASE | asr_api_base | 空（不转写，没字幕的留在等转写） |
| 转写模型名 | --asr-model | SPARK_CLOUD_ASR_MODEL | asr_model | 空 |
| 每个订阅一次最多处理几条 | --max-items | SPARK_CLOUD_MAX_ITEMS | max_items | 5 |

私有区（第 2 步第 2 批，cloud/private/files.py；v0.4 第 2 批加图片、PDF 两项，第 3 批加回收区天数）另有六项，由 load_private 读，
优先级：环境变量 > cloud.json > 默认值：

| 项 | 环境变量 | cloud.json | 默认值 |
|---|---|---|---|
| 每个账号私有区的总量上限（MB） | SPARK_CLOUD_PRIVATE_QUOTA_MB | private_quota_mb | 2048 |
| 私有区单个 .md 文件的上限（MB） | SPARK_CLOUD_PRIVATE_FILE_MB | private_file_mb | 8 |
| 私有区单张图片（png、jpg、jpeg、gif、webp）的上限（MB） | SPARK_CLOUD_PRIVATE_IMAGE_MB | private_image_mb | 20 |
| 私有区单个 PDF 的上限（MB） | SPARK_CLOUD_PRIVATE_PDF_MB | private_pdf_mb | 50 |
| 每个账号私有区的条目数上限（文件加文件夹，含回收区） | SPARK_CLOUD_PRIVATE_MAX_ENTRIES | private_max_entries | 50000 |
| 回收区保留几天（worker 每天清一次过期的，最少 1） | SPARK_CLOUD_PRIVATE_TRASH_DAYS | private_trash_days | 30 |

管理后台（第 2 步第 6 批，cloud/console/）另有一项，由 load_console 读，优先级同上：

| 项 | 命令行 | 环境变量 | cloud.json | 默认值 |
|---|---|---|---|---|
| 管理后台的端口 | --console-port（只在 console 子命令上） | SPARK_CLOUD_CONSOLE_PORT | console_port | 8781 |

管理后台也只听 127.0.0.1（第 2 步方案 4.2 节），同样没有监听地址这一项。

预算（第 2 步第 8 批，方案第 6 节）另有三项，由 load_budget 读。只认 cloud.json 和默认值，不认命令行和环境变量：
worker 和管理后台是两个进程，环境变量可能不一样，两边看到的默认上限必须是同一个数。

| 项 | cloud.json | 默认值 |
|---|---|---|
| 每月预算上限（美元，模型花费） | budget_usd | 500 |
| 到上限的百分之多少记一次提醒 | budget_warn_percent | 80 |
| 转写每分钟的单价（美元）。眼下不用：Spark Cloud 暂不处理需要转写的节目 | asr_usd_per_minute | 0 |

管理员在后台改的上限存在数据库的 server_settings 里，优先于 budget_usd（cloud/public/spend_store.py）。

发信（忘记密码的验证码，cloud/mailer/）分两处配，由 load_mail_file 和 load_mail 读：

cloud.json 的 mail 对象（spark 用户能改这个文件，所以只放不影响「往哪儿登录」的项）：

| mail 里的项 | 说明 | 默认值 |
|---|---|---|
| enabled | 开不开自助找回密码（true / false） | false |
| from_addr | 发件地址 | 无，enabled 时必填 |
| from_name | 发件人名字 | Spark Cloud |

SMTP 往哪儿登录由 root 管：/etc/spark/mailer.conf（root 所有，spark 用户不能写），经 spark-mailer.service 的
EnvironmentFile 进 mailer 的环境变量，只有 mailer 读：

| 环境变量 | 说明 | 默认值 |
|---|---|---|
| SPARK_CLOUD_SMTP_HOST | SMTP 服务器的域名（不带协议、端口，不能是 IP） | 无，enabled 时必填 |
| SPARK_CLOUD_SMTP_PORT | 只能是 587 或 465（GCE 挡 25 端口） | 跟 security 配对 |
| SPARK_CLOUD_SMTP_SECURITY | starttls（配 587）或 ssl（配 465） | starttls |
| SPARK_CLOUD_SMTP_USERNAME | SMTP 用户名；空表示不登录 | 空 |
| SPARK_CLOUD_PUBLIC_URL | 可选的覆盖项。形如 https://spark.example.com：只认 https 加小写域名，不带端口、路径。验证码邮件里写找回密码网页的地址（<它>/account/reset）；没配就用 https://<主域名>（site.env 的 SPARK_CLOUD_DOMAIN） | 主域名 |

cloud.json 的 mail 里出现 host、port、security、username、public_url：拒绝启动，提示改到 /etc/spark/mailer.conf。
SMTP 密码也不放 cloud.json：只从 mailer 的环境变量 SPARK_CLOUD_SMTP_PASSWORD 读。mail 里写了 password 这类不认识的项，报错。
接口进程只读 mail.enabled（load_mail_file）；mailer 读全部（load_mail）。写错就拒绝启动。

钥匙只从 worker 自己的环境变量读（SPARK_CLOUD_OPENROUTER_API_KEY、SPARK_CLOUD_ASR_API_KEY，方案 7.2 节），
不从命令行、cloud.json 读；这里也不读钥匙，由 cloud/processing/policy.py 读和核对。

数据根目录没有默认值：云端不猜位置，也不落到 ~/.spark。
cloud.json 不放钥匙（方案第 7 节）。文件里出现不认识的项，报错。
接口只听 127.0.0.1（方案 5.1），所以这里没有监听地址这一项。

这个模块只用标准库。它不导入 core、apps、server。
"""

from __future__ import annotations

import decimal
import json
import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

FILE_NAME = "cloud.json"
DEFAULT_PORT = 8780
DEFAULT_CHECK_INTERVAL = 3600
DEFAULT_MAX_ITEMS = 5
MAX_MAX_ITEMS = 100
WORKER_FILE_KEYS = ("overall_model", "asr_api_base", "asr_model", "max_items")
DEFAULT_PRIVATE_QUOTA_MB = 2048
MAX_PRIVATE_QUOTA_MB = 1024 * 1024       # 1 TB：只挡写错的数
DEFAULT_PRIVATE_FILE_MB = 8
MAX_PRIVATE_FILE_MB = 64
DEFAULT_PRIVATE_IMAGE_MB = 20
DEFAULT_PRIVATE_PDF_MB = 50
MAX_PRIVATE_UPLOAD_MB = 1024             # 图片、PDF 的上限只挡写错的数；调大要跟着改 Caddyfile 的 max_size
DEFAULT_PRIVATE_MAX_ENTRIES = 50_000
DEFAULT_PRIVATE_TRASH_DAYS = 30
# 私有录音转写用的模型名。写在配置里，换名字不用改代码；默认值要用真密钥传一段短录音试通才算验证过。
DEFAULT_PRIVATE_TRANSCRIBE_MODEL = "gpt-transcribe"
MAX_PRIVATE_TRASH_DAYS = 3650             # 只挡写错的数
MAX_PRIVATE_MAX_ENTRIES = 10_000_000     # 只挡写错的数
PRIVATE_FILE_KEYS = ("private_quota_mb", "private_file_mb", "private_max_entries", "private_image_mb",
                     "private_pdf_mb", "private_trash_days", "private_transcribe_model")
DEFAULT_CONSOLE_PORT = 8781
CONSOLE_FILE_KEYS = ("console_port",)
MICROS_PER_USD = 1_000_000
DEFAULT_BUDGET_USD = 500
MAX_BUDGET_USD = 1_000_000               # 只挡写错的数
DEFAULT_BUDGET_WARN_PERCENT = 80
DEFAULT_ASR_USD_PER_MINUTE = 0
MAX_ASR_USD_PER_MINUTE = 100
BUDGET_FILE_KEYS = ("budget_usd", "budget_warn_percent", "asr_usd_per_minute")
MAIL_FILE_KEYS = ("mail",)
FILE_KEYS = (("domain", "port", "model", "check_interval") + WORKER_FILE_KEYS + PRIVATE_FILE_KEYS + CONSOLE_FILE_KEYS
             + BUDGET_FILE_KEYS + MAIL_FILE_KEYS)

ENV_DATA_ROOT = "SPARK_CLOUD_DATA"
ENV_DOMAIN = "SPARK_CLOUD_DOMAIN"
# 站点设置在主机上只放 /etc/spark/site.env（root 0644，不保密）：主域名、旧域名（别名）、部署名。
# caddy、spark-api、spark-mailer 用 EnvironmentFile 读它（systemd 以 root 读，/etc/spark 保持 root 0700）。
# cloud.json 的 domain 只是 admin init 写下的旧记录：以 site.env 为准。两边都有又对不上时，load 拒绝（见 load）。
ENV_DOMAIN_ALIASES = "SPARK_CLOUD_DOMAIN_ALIASES"
ENV_DEPLOY_NAME = "SPARK_DEPLOY_NAME"
SITE_ENV = "/etc/spark/site.env"
ENV_PORT = "SPARK_CLOUD_PORT"
ENV_MODEL = "SPARK_CLOUD_MODEL"
ENV_CHECK_INTERVAL = "SPARK_CLOUD_CHECK_INTERVAL"
ENV_OVERALL_MODEL = "SPARK_CLOUD_OVERALL_MODEL"
ENV_ASR_API_BASE = "SPARK_CLOUD_ASR_API_BASE"
ENV_ASR_MODEL = "SPARK_CLOUD_ASR_MODEL"
ENV_MAX_ITEMS = "SPARK_CLOUD_MAX_ITEMS"
ENV_PRIVATE_QUOTA_MB = "SPARK_CLOUD_PRIVATE_QUOTA_MB"
ENV_PRIVATE_FILE_MB = "SPARK_CLOUD_PRIVATE_FILE_MB"
ENV_PRIVATE_MAX_ENTRIES = "SPARK_CLOUD_PRIVATE_MAX_ENTRIES"
ENV_PRIVATE_IMAGE_MB = "SPARK_CLOUD_PRIVATE_IMAGE_MB"
ENV_PRIVATE_PDF_MB = "SPARK_CLOUD_PRIVATE_PDF_MB"
ENV_PRIVATE_TRASH_DAYS = "SPARK_CLOUD_PRIVATE_TRASH_DAYS"
ENV_PRIVATE_TRANSCRIBE_MODEL = "SPARK_CLOUD_PRIVATE_TRANSCRIBE_MODEL"
ENV_CONSOLE_PORT = "SPARK_CLOUD_CONSOLE_PORT"
# 发信进程（mailer）的 SMTP 密码。只从 mailer 自己的环境变量读（cloud/mailer/main.py），不读 cloud.json
ENV_SMTP_PASSWORD = "SPARK_CLOUD_SMTP_PASSWORD"

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class ConfigError(ValueError):
    """配置缺项或写错了。错在哪一项、来自哪里，都在消息里。"""


@dataclass(frozen=True)
class CloudConfig:
    data_root: str = ""
    domain: str = ""
    aliases: tuple = ()          # 旧域名：Host 检查和 Caddy 也认它们（SPARK_CLOUD_DOMAIN_ALIASES）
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


def _aliases(value, where: str) -> tuple:
    """空格分隔的旧域名。每个都要是域名；去重，保持顺序。"""
    if not value:
        return ()
    out = []
    for part in str(value).split():
        d = _domain(part, where)
        if d not in out:
            out.append(d)
    return tuple(out)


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
    aliases = _aliases(envv(ENV_DOMAIN_ALIASES), f"环境变量 {ENV_DOMAIN_ALIASES}")
    env_domain = envv(ENV_DOMAIN)
    file_domain = file.get("domain")
    if env_domain and file_domain not in (None, "") and cli("domain") is None:     # 命令行给了 --domain：以它为准，不做这条检查
        # site.env 和 cloud.json 都有域名：cloud.json 的只能是主域名或别名之一，否则拒绝（站点设置只在 site.env 里改）
        known = {_domain(env_domain, f"环境变量 {ENV_DOMAIN}")} | set(aliases)
        if _domain(file_domain, f"{FILE_NAME} 的 domain") not in known:
            raise ConfigError(f"{FILE_NAME} 的 domain（{file_domain}）跟站点设置 {SITE_ENV} 的 {ENV_DOMAIN}（{env_domain}）"
                              f"对不上，也不在 {ENV_DOMAIN_ALIASES} 里。站点设置只在 {SITE_ENV} 里改："
                              f"用 spark-release set-domain 改域名（它会顺手把 {FILE_NAME} 的 domain 同步成新的）")
    port = pick("port", ENV_PORT, DEFAULT_PORT, _port)
    model = pick("model", ENV_MODEL, "", _text)
    interval = pick("check_interval", ENV_CHECK_INTERVAL, DEFAULT_CHECK_INTERVAL, _interval)
    if need_domain and not domain:
        raise ConfigError(f"缺对外域名。用 --domain、环境变量 {ENV_DOMAIN}，或在 {os.path.join(root, FILE_NAME)} 里写 domain")
    return CloudConfig(data_root=root, domain=domain, aliases=aliases, port=port, model=model, check_interval=interval, sources=sources)


# ---------------------------------------------------------------- 处理进程的几项（第 6 批）

@dataclass(frozen=True)
class WorkerConfig:
    overall_model: str = ""
    asr_api_base: str = ""
    asr_model: str = ""
    max_items: int = DEFAULT_MAX_ITEMS
    sources: dict = field(default_factory=dict, compare=False)


def add_worker_options(p) -> None:
    """worker 和 admin subscription check 共用的命令行选项（argparse）。放在这里，接口进程建命令行时
    不用导入处理相关的模块。"""
    p.add_argument("--overall-model", dest="overall_model", help="总结用的模型名（默认跟逐条的同一个）")
    p.add_argument("--asr-api-base", dest="asr_api_base", help="转写 API 地址（https，不配就不转写）")
    p.add_argument("--asr-model", dest="asr_model", help="转写模型名")
    p.add_argument("--max-items", dest="max_items", help=f"每个订阅一次最多处理几条（默认 {DEFAULT_MAX_ITEMS}）")


def _max_items(value, where: str) -> int:
    n = _int(value, where, "每个订阅一次最多处理的条数")
    if not 1 <= n <= MAX_MAX_ITEMS:
        raise ConfigError(f"{where}：每个订阅一次最多处理的条数要在 1 到 {MAX_MAX_ITEMS} 之间，收到 {n}")
    return n


def load_worker(cfg: CloudConfig, args=None, env: Optional[Mapping[str, str]] = None) -> WorkerConfig:
    """处理进程的几项。cfg 是 load() 的结果（用它的数据根目录找 cloud.json）。只核对格式；
    后端、地址合不合规由 cloud/processing/policy.py 在交出去之前核。"""
    env = os.environ if env is None else env
    file = read_file(cfg.data_root)
    sources = {}

    def pick(key, env_name, default, convert):
        flag = "--" + key.replace("_", "-")
        cli = getattr(args, key, None) if args is not None else None
        for src, v, where in (("cli", cli, f"命令行 {flag}"),
                              ("env", env.get(env_name), f"环境变量 {env_name}"),
                              ("file", file.get(key), f"{FILE_NAME} 的 {key}")):
            if v is not None and v != "":
                sources[key] = src
                return convert(v, where)
        sources[key] = "default"
        return default

    return WorkerConfig(
        overall_model=pick("overall_model", ENV_OVERALL_MODEL, "", _text),
        asr_api_base=pick("asr_api_base", ENV_ASR_API_BASE, "", _text),
        asr_model=pick("asr_model", ENV_ASR_MODEL, "", _text),
        max_items=pick("max_items", ENV_MAX_ITEMS, DEFAULT_MAX_ITEMS, _max_items),
        sources=sources,
    )


# ---------------------------------------------------------------- 私有区的两项（第 2 步第 2 批）

@dataclass(frozen=True)
class PrivateConfig:
    quota_mb: int = DEFAULT_PRIVATE_QUOTA_MB
    file_mb: int = DEFAULT_PRIVATE_FILE_MB
    max_entries: int = DEFAULT_PRIVATE_MAX_ENTRIES
    image_mb: int = DEFAULT_PRIVATE_IMAGE_MB
    pdf_mb: int = DEFAULT_PRIVATE_PDF_MB
    trash_days: int = DEFAULT_PRIVATE_TRASH_DAYS
    transcribe_model: str = DEFAULT_PRIVATE_TRANSCRIBE_MODEL
    sources: dict = field(default_factory=dict, compare=False)


def _model_name(value, where: str) -> str:
    text = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", text):
        raise ConfigError(f"{where}：转写模型名只能是字母、数字、点、下划线和连字符，最长 64 个字符")
    return text


def _mb(lo: int, hi: int, what: str):
    def convert(value, where: str) -> int:
        n = _int(value, where, what)
        if not lo <= n <= hi:
            raise ConfigError(f"{where}：{what}要在 {lo} 到 {hi} 之间，收到 {n}")
        return n
    return convert


def load_private(cfg: CloudConfig, env: Optional[Mapping[str, str]] = None) -> PrivateConfig:
    """私有区的总量上限、三类单个文件上限（.md、图片、PDF，MB）、条目数上限和回收区保留天数。cfg 是 load() 的结果（用它的数据根目录找 cloud.json）。"""
    env = os.environ if env is None else env
    file = read_file(cfg.data_root)
    sources = {}

    def pick(key, env_name, default, convert):
        for src, v, where in (("env", env.get(env_name), f"环境变量 {env_name}"),
                              ("file", file.get(key), f"{FILE_NAME} 的 {key}")):
            if v is not None and v != "":
                sources[key] = src
                return convert(v, where)
        sources[key] = "default"
        return default

    return PrivateConfig(
        quota_mb=pick("private_quota_mb", ENV_PRIVATE_QUOTA_MB, DEFAULT_PRIVATE_QUOTA_MB,
                      _mb(1, MAX_PRIVATE_QUOTA_MB, "私有区的总量上限（MB）")),
        file_mb=pick("private_file_mb", ENV_PRIVATE_FILE_MB, DEFAULT_PRIVATE_FILE_MB,
                     _mb(1, MAX_PRIVATE_FILE_MB, "私有区单个文件的上限（MB）")),
        max_entries=pick("private_max_entries", ENV_PRIVATE_MAX_ENTRIES, DEFAULT_PRIVATE_MAX_ENTRIES,
                         _mb(1, MAX_PRIVATE_MAX_ENTRIES, "私有区的条目数上限")),
        image_mb=pick("private_image_mb", ENV_PRIVATE_IMAGE_MB, DEFAULT_PRIVATE_IMAGE_MB,
                      _mb(1, MAX_PRIVATE_UPLOAD_MB, "私有区单张图片的上限（MB）")),
        pdf_mb=pick("private_pdf_mb", ENV_PRIVATE_PDF_MB, DEFAULT_PRIVATE_PDF_MB,
                    _mb(1, MAX_PRIVATE_UPLOAD_MB, "私有区单个 PDF 的上限（MB）")),
        trash_days=pick("private_trash_days", ENV_PRIVATE_TRASH_DAYS, DEFAULT_PRIVATE_TRASH_DAYS,
                        _mb(1, MAX_PRIVATE_TRASH_DAYS, "回收区保留的天数")),
        transcribe_model=pick("private_transcribe_model", ENV_PRIVATE_TRANSCRIBE_MODEL,
                              DEFAULT_PRIVATE_TRANSCRIBE_MODEL, _model_name),
        sources=sources,
    )


# ---------------------------------------------------------------- 管理后台的一项（第 2 步第 6 批）

@dataclass(frozen=True)
class ConsoleConfig:
    port: int = DEFAULT_CONSOLE_PORT
    sources: dict = field(default_factory=dict, compare=False)


def load_console(cfg: CloudConfig, args=None, env: Optional[Mapping[str, str]] = None) -> ConsoleConfig:
    """管理后台的端口。cfg 是 load() 的结果（用它的数据根目录找 cloud.json）。
    命令行的选项名是 --console-port（argparse 里的 dest 是 console_port）。"""
    env = os.environ if env is None else env
    file = read_file(cfg.data_root)
    sources = {}
    cli = getattr(args, "console_port", None) if args is not None else None
    for src, v, where in (("cli", cli, "命令行 --console-port"),
                          ("env", env.get(ENV_CONSOLE_PORT), f"环境变量 {ENV_CONSOLE_PORT}"),
                          ("file", file.get("console_port"), f"{FILE_NAME} 的 console_port")):
        if v is not None and v != "":
            sources["console_port"] = src
            return ConsoleConfig(port=_port(v, where), sources=sources)
    sources["console_port"] = "default"
    return ConsoleConfig(port=DEFAULT_CONSOLE_PORT, sources=sources)


# ---------------------------------------------------------------- 预算的三项（第 2 步第 8 批）

@dataclass(frozen=True)
class BudgetConfig:
    budget_micros: int = DEFAULT_BUDGET_USD * MICROS_PER_USD
    warn_percent: int = DEFAULT_BUDGET_WARN_PERCENT
    asr_micros_per_minute: int = 0          # 眼下不用（方案 6.6 节）
    sources: dict = field(default_factory=dict, compare=False)


def usd_to_micros(value, where: str, hi: int) -> int:
    """美元金额换成整数的百万分之一美元。收整数、小数和数字写法的文字；不收 bool、负数、
    NaN、无穷、超过 hi 美元的、小数超过 6 位的。按十进制换算，不经过浮点相乘。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError(f"{where}：要是美元金额（数字），收到 {value!r}")
    text = str(value).strip()
    try:
        d = decimal.Decimal(text)
    except (decimal.InvalidOperation, ValueError):
        raise ConfigError(f"{where}：要是美元金额（数字），收到 {value!r}") from None
    if not d.is_finite() or d < 0 or d > hi:
        raise ConfigError(f"{where}：要在 0 到 {hi} 美元之间，收到 {value!r}")
    micros = d * MICROS_PER_USD
    if micros != micros.to_integral_value():
        raise ConfigError(f"{where}：小数最多 6 位，收到 {value!r}")
    return int(micros)


def load_budget(data_root: str) -> BudgetConfig:
    """预算的三项。只读 <数据根目录>/cloud.json，没写的用默认值。"""
    file = read_file(data_root)
    sources = {}

    def pick(key, default, convert):
        v = file.get(key)
        if v is not None and v != "":
            sources[key] = "file"
            return convert(v, f"{FILE_NAME} 的 {key}")
        sources[key] = "default"
        return default

    def percent(value, where):
        n = _int(value, where, "提醒线（百分比）")
        if not 1 <= n <= 100:
            raise ConfigError(f"{where}：提醒线要在 1 到 100 之间，收到 {n}")
        return n

    return BudgetConfig(
        budget_micros=pick("budget_usd", DEFAULT_BUDGET_USD * MICROS_PER_USD,
                           lambda v, w: usd_to_micros(v, w, MAX_BUDGET_USD)),
        warn_percent=pick("budget_warn_percent", DEFAULT_BUDGET_WARN_PERCENT, percent),
        asr_micros_per_minute=pick("asr_usd_per_minute", 0,
                                   lambda v, w: usd_to_micros(v, w, MAX_ASR_USD_PER_MINUTE)),
        sources=sources,
    )


# ---------------------------------------------------------------- 发信的一段（忘记密码的验证码）

MAIL_KEYS = ("enabled", "from_addr", "from_name")                 # cloud.json 的 mail 只认这三项
MAIL_SMTP_KEYS = ("host", "port", "security", "username", "public_url")   # 这几项只能放 /etc/spark/mailer.conf（root 管）
MAILER_CONF = "/etc/spark/mailer.conf"
ENV_SMTP_HOST = "SPARK_CLOUD_SMTP_HOST"
ENV_SMTP_PORT = "SPARK_CLOUD_SMTP_PORT"
ENV_SMTP_SECURITY = "SPARK_CLOUD_SMTP_SECURITY"
ENV_SMTP_USERNAME = "SPARK_CLOUD_SMTP_USERNAME"
ENV_PUBLIC_URL = "SPARK_CLOUD_PUBLIC_URL"         # 可选：找回密码网页的地址前缀，只有 mailer 读
MAIL_PORTS = {"starttls": 587, "ssl": 465}       # GCE 挡 25 端口；只认这两种，端口和加密方式要配对
DEFAULT_MAIL_FROM_NAME = "Spark Cloud"
MAX_MAIL_FIELD = 200
_MAIL_ADDR = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@([A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,24}$")


@dataclass(frozen=True)
class MailConfig:
    enabled: bool = False
    host: str = ""
    port: int = 587
    security: str = "starttls"
    username: str = ""
    from_addr: str = ""
    from_name: str = DEFAULT_MAIL_FROM_NAME
    public_url: str = ""          # 找回密码网页的地址前缀，形如 https://spark.example.com。默认是 https://<主域名>；mailer.conf 的 SPARK_CLOUD_PUBLIC_URL 可覆盖。由 load_mail 填

    @property
    def login(self) -> bool:
        return bool(self.username)


def _mail_text(value, where: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{where}：要是文字，收到 {value!r}")
    text = value.strip()
    if len(text) > MAX_MAIL_FIELD or any(not ch.isprintable() for ch in text):
        raise ConfigError(f"{where}：不能有换行、控制字符，最多 {MAX_MAIL_FIELD} 个字符")
    return text


def _public_url(value, where: str) -> str:
    """只认 https://<域名>：不带端口、路径（连结尾的 / 也不要）、查询串、用户名。空串表示没配。"""
    text = _mail_text(value, where)
    if not text:
        return ""
    rest = text[len("https://"):] if text.startswith("https://") else ""
    bad = not rest or any(ch in rest for ch in "/?#@:\\ ")
    if bad:
        raise ConfigError(f"{where}：要写 https://<域名>（如 https://spark.example.com），"
                          f"不带端口、路径（结尾的 / 也不要）、查询串。收到 {value!r}")
    host = _domain(rest, where)
    if host != rest:
        raise ConfigError(f"{where}：域名要小写，结尾不带点。收到 {value!r}")
    return f"https://{host}"


def load_mail_file(data_root: str) -> MailConfig:
    """cloud.json 的 mail 段：只有 enabled、from_addr、from_name（SMTP 的 host 等四项都是默认值）。
    没写就是不开。写了 host、port、security、username 任何一项：拒绝（它们只能放 /etc/spark/mailer.conf，
    spark 用户能改 cloud.json，不能让它决定往哪儿登录）。写错抛 ConfigError。接口进程用这个。"""
    file = read_file(data_root)
    raw = file.get("mail")
    if raw is None:
        return MailConfig()
    where = f"{FILE_NAME} 的 mail"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}：要是对象")
    moved = [k for k in MAIL_SMTP_KEYS if k in raw]
    if moved:
        raise ConfigError(f"{where}：{', '.join(moved)} 不能放在 {FILE_NAME} 里（spark 用户能改这个文件）。"
                          f"改到 {MAILER_CONF}（root 管，变量名 SPARK_CLOUD_SMTP_HOST 这类；public_url 是 {ENV_PUBLIC_URL}），再删掉这几项")
    unknown = sorted(set(raw) - set(MAIL_KEYS))
    if unknown:
        hint = "（SMTP 密码不放 cloud.json，放 mailer 的密钥）" if any("pass" in k.lower() for k in unknown) else ""
        raise ConfigError(f"{where}：不认识的项 {', '.join(unknown)}{hint}（只认 {', '.join(MAIL_KEYS)}）")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled：要是 true 或 false，收到 {enabled!r}")
    from_addr = _mail_text(raw.get("from_addr", "") or "", f"{where}.from_addr")
    if from_addr and not _MAIL_ADDR.match(from_addr):
        raise ConfigError(f"{where}.from_addr：要是邮箱地址，收到 {from_addr!r}")
    from_name = _mail_text(raw.get("from_name", DEFAULT_MAIL_FROM_NAME) or DEFAULT_MAIL_FROM_NAME,
                           f"{where}.from_name")
    if enabled and not from_addr:
        raise ConfigError(f"{where}：开了发信（enabled）要写 from_addr")
    return MailConfig(enabled=enabled, from_addr=from_addr, from_name=from_name)


def load_mail(data_root: str, env: Optional[Mapping[str, str]] = None, domain: str = "") -> MailConfig:
    """mailer 用：cloud.json 的 mail 段（load_mail_file）加 /etc/spark/mailer.conf 经环境变量给的 SMTP 四项。
    env 不给就读 os.environ。没开发信（enabled 为假）时不核对 SMTP 四项。写错抛 ConfigError。
    找回密码网页地址：mailer.conf 的 SPARK_CLOUD_PUBLIC_URL 是可选的覆盖项；没写就用 https://<domain>（主域名）。"""
    base = load_mail_file(data_root)
    if not base.enabled:
        return base
    src = os.environ if env is None else env
    where = f"{MAILER_CONF}（{ENV_SMTP_HOST} 等）"

    def get(name: str) -> str:
        value = src.get(name) or ""
        return _mail_text(value, f"{where} 的 {name}") if value else ""

    security = get(ENV_SMTP_SECURITY) or "starttls"
    if security not in MAIL_PORTS:
        raise ConfigError(f"{where}：{ENV_SMTP_SECURITY} 只能是 starttls 或 ssl，收到 {security!r}")
    port_text = get(ENV_SMTP_PORT)
    if port_text:
        if not port_text.isascii() or not port_text.isdigit():
            raise ConfigError(f"{where}：{ENV_SMTP_PORT} 只能是 587（starttls）或 465（ssl），收到 {port_text!r}")
        port = int(port_text)
    else:
        port = MAIL_PORTS[security]
    if port not in MAIL_PORTS.values():
        raise ConfigError(f"{where}：{ENV_SMTP_PORT} 只能是 587（starttls）或 465（ssl），收到 {port!r}")
    if MAIL_PORTS[security] != port:
        raise ConfigError(f"{where}：security 是 {security} 时端口要是 {MAIL_PORTS[security]}，收到 {port}")
    host_text = get(ENV_SMTP_HOST)
    host = _domain(host_text, f"{where} 的 {ENV_SMTP_HOST}") if host_text else ""
    if not host:
        raise ConfigError(f"开了发信（enabled）要在 {MAILER_CONF} 里写 {ENV_SMTP_HOST}"
                          f"（文件不存在时照 cloud/deploy/mailer.conf.example 建一个）")
    username = get(ENV_SMTP_USERNAME)
    public_url = _public_url(get(ENV_PUBLIC_URL), f"{where} 的 {ENV_PUBLIC_URL}")
    if not public_url and domain:
        public_url = f"https://{_domain(domain, '主域名')}"
    return MailConfig(enabled=True, host=host, port=port, security=security, username=username,
                      from_addr=base.from_addr, from_name=base.from_name, public_url=public_url)
