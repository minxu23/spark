"""模型和转写配置的组装与核对（云端第 1 步方案第 7 节）。只许 OpenRouter 官方地址和云端转写 API。

- 模型：后端写死 openrouter，地址写死 https://openrouter.ai/api/v1。不是这两个就拒（PolicyError）。
  core/llm_gate.gate_key 遇到官方地址直接返回 None，不读设置里的 Ollama 地址，所以不用往下传 ollama_base。
- 转写：后端写死 openai_audio；地址要是 https、写的是域名（不收 IP 写法），不能是 localhost、*.local、
  *.internal 这类本机或内网名字；不能带账号密码、查询串。没配地址就是「不转写」：没字幕的条目留在等转写。
- 钥匙只从调用方给的环境变量字典读（worker 进程自己的环境变量，方案 7.2 节），过一遍 core/keys.clean
  （带换行、空白、控制字符的当没配）。缺钥匙就拒：不把缺钥匙的配置交给处理代码（那里的提示会带出本机的钥匙目录）。
- 这里不发任何请求。核对在组装时做完，处理代码拿到的配置都已经合规。
- 钥匙不进 repr、报错和日志。

这个模块不导入 apps：交给处理代码的是这里的两个数据类，seam.py 再换成 apps 里的类型。
"""

from __future__ import annotations

import ipaddress
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Mapping, Optional

from core import keys as core_keys

OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"   # 同 core/llm.OPENROUTER_API_BASE（测试核对一致）
MODEL_BACKEND = "openrouter"
ASR_BACKEND = "openai_audio"

ENV_OPENROUTER_KEY = "SPARK_CLOUD_OPENROUTER_API_KEY"
ENV_ASR_KEY = "SPARK_CLOUD_ASR_API_KEY"

_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet", ".test",
                   ".invalid", ".example", ".home.arpa")
_LOCAL_NAMES = ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")


class PolicyError(ValueError):
    """配置不合规。消息里只有项名和原因，不带钥匙。"""


@dataclass(frozen=True)
class ModelConfig:
    backend: str
    api_base: str
    model: str
    overall_model: str
    api_key: str = field(repr=False)

    def llm(self) -> dict:
        """交给 apps/summit 的 tracking.run_batch、pipeline.process_job 的模型配置。"""
        return {"backend": self.backend, "api_base": self.api_base, "model": self.model, "api_key": self.api_key}


@dataclass(frozen=True)
class ASRSettings:
    backend: str            # "" 表示不转写
    api_base: str
    model: str
    api_key: str = field(repr=False)

    @property
    def enabled(self) -> bool:
        return bool(self.backend)


ASR_OFF = ASRSettings(backend="", api_base="", model="", api_key="")


@dataclass(frozen=True)
class Policy:
    model: ModelConfig
    asr: ASRSettings


def _key(env: Mapping[str, str], name: str, what: str) -> str:
    raw = env.get(name) or ""
    key = core_keys.clean(raw)
    if not key or key != raw.strip():   # 多行的也拒：core/keys.clean 只取第一行，这里不猜哪一行才是钥匙
        if raw.strip():
            raise PolicyError(f"{what}的钥匙（环境变量 {name}）里夹着空白或控制字符")
        raise PolicyError(f"缺{what}的钥匙：在 worker 的环境变量 {name} 里放")
    return key


def _model_name(value: str, what: str) -> str:
    text = (value or "").strip()
    if not text:
        raise PolicyError(f"缺{what}")
    if any(ch.isspace() or not ch.isprintable() for ch in text) or len(text) > 200:
        raise PolicyError(f"{what}写法不对：{text[:60]!r}")
    return text


def check_model(backend: str, api_base: str) -> None:
    """后端必须是 openrouter，地址必须是 OpenRouter 官方地址（末尾的 / 不算）。"""
    if backend != MODEL_BACKEND:
        raise PolicyError(f"模型后端只能是 {MODEL_BACKEND}，收到 {backend!r}")
    if (api_base or "").strip().rstrip("/") != OPENROUTER_API_BASE:
        raise PolicyError(f"模型地址只能是 {OPENROUTER_API_BASE}，收到 {api_base!r}")


def check_asr_url(url: str) -> str:
    """转写地址：https、写域名、不是本机或内网的名字。合规返回去掉末尾 / 的地址。"""
    text = (url or "").strip()
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise PolicyError("转写地址写法不对") from None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https":
        raise PolicyError("转写地址要用 https://")
    if not host:
        raise PolicyError("转写地址缺主机名")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise PolicyError("转写地址不能带账号密码、查询串或 #")
    if any(ch.isspace() for ch in text):
        raise PolicyError("转写地址里不能有空白")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise PolicyError(f"转写地址要写域名，不收 IP 写法：{host}")
    # 最后一段要以字母开头、只含字母数字和连字符：挡住 127.1、0x7f.1、0177.0.0.1、169.254.43518 这类
    # ipaddress 不认、但系统解析器（inet_aton）会当成 IP 的简写
    if not re.fullmatch(r"[a-z][a-z0-9-]*", host.rsplit(".", 1)[-1]) or host.rsplit(".", 1)[-1].startswith("0x"):
        raise PolicyError(f"转写地址要写域名，不收 IP 写法：{host}")
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES) or "." not in host:
        raise PolicyError(f"转写地址是本机或内网的名字：{host}")
    if port is not None and not 1 <= port <= 65535:
        raise PolicyError("转写地址的端口不对")
    return text.rstrip("/")


def check_asr(backend: str, api_base: str) -> None:
    if backend != ASR_BACKEND:
        raise PolicyError(f"转写后端只能是 {ASR_BACKEND}，收到 {backend!r}")
    check_asr_url(api_base)


def build(*, model: str, overall_model: str = "", asr_api_base: str = "", asr_model: str = "",
          env: Optional[Mapping[str, str]] = None) -> Policy:
    """按 cloud.json 的几项和 worker 的环境变量组一份配置。不合规抛 PolicyError，不发请求。"""
    env = os.environ if env is None else env
    model_cfg = ModelConfig(backend=MODEL_BACKEND, api_base=OPENROUTER_API_BASE,
                            model=_model_name(model, "模型名（--model、SPARK_CLOUD_MODEL 或 cloud.json 的 model）"),
                            overall_model=(_model_name(overall_model, "总结用的模型名") if (overall_model or "").strip()
                                           else ""),
                            api_key=_key(env, ENV_OPENROUTER_KEY, "OpenRouter "))
    if not (asr_api_base or "").strip():
        if (asr_model or "").strip():
            raise PolicyError("给了转写模型名，却没给转写地址（asr_api_base）")
        return Policy(model=model_cfg, asr=ASR_OFF)
    asr = ASRSettings(backend=ASR_BACKEND, api_base=check_asr_url(asr_api_base),
                      model=_model_name(asr_model, "转写模型名（asr_model）"),
                      api_key=_key(env, ENV_ASR_KEY, "转写 API "))
    return Policy(model=model_cfg, asr=asr)


def verify(policy: Policy) -> None:
    """交给处理代码之前再核一遍（防止调用方自己拼了一份不合规的）。"""
    m = policy.model
    check_model(m.backend, m.api_base)
    _model_name(m.model, "模型名")
    if not m.api_key or core_keys.clean(m.api_key) != m.api_key:
        raise PolicyError("OpenRouter 的钥匙缺了或写法不对")
    a = policy.asr
    if a.enabled:
        check_asr(a.backend, a.api_base)
        _model_name(a.model, "转写模型名")
        if not a.api_key or core_keys.clean(a.api_key) != a.api_key:
            raise PolicyError("转写 API 的钥匙缺了或写法不对")
    elif a.api_base or a.model or a.api_key:
        raise PolicyError("转写没开，却带着地址、模型名或钥匙")
