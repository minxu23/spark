"""
Spark 的全局设置：存储位置和 AI 默认值，一份文件、所有 app 共用。

以前每个 app 各记各的：笔记洞察把上次填的目录、后端、模型存在浏览器 localStorage，
Summit 的表单每次打开都从写死的默认值开始，信息跟进的小结篇幅又单独存了一份。
这里统一成服务端一个文件，设置页（/settings）读写它，各 app 的表单从这里取默认值。

文件位置：~/.spark/settings.json（跟 ~/.spark/keys 放在一起；设了 SPARK_HOME 就在它下面）。环境变量
SPARK_SETTINGS_FILE 可以指到别处——测试、临时起的第二个实例都靠它，免得碰到真设置。

取值的先后：任务/表单上明确填的值 > 这里保存的默认值 > 代码里的内置默认值。
环境变量（比如 SPARK_VAULT）在运行时仍然压过这里保存的值，设置页会标出来。
任务上临时改的值只作用于那一次任务，不会写回这个文件。

这里保存的值一律用"空"（空串 / None）表示"没设，用内置默认"，所以没有设置文件、
或者文件里某一项留空时，行为跟加这个功能之前完全一样。

文件里不存任何 API Key：设置页只显示 key 有没有、从哪来。
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import threading
import time

from core import atomic

CURRENT_VERSION = 1
SETTINGS_ENV = "SPARK_SETTINGS_FILE"
DEFAULT_PATH = os.path.expanduser("~/.spark/settings.json")

BACKENDS = ("api", "openrouter", "openai_compatible", "cli", "ollama")
# Spark 智能体的默认档位：Haiku 与 Sonnet 之间。2026-12-12 用「改图标」请求实测，
# Gemini 3.8 Flash 3/3 出卡片；GPT-6.1 Terra 3/3 回的 JSON 解析不出来；Kimi K2.6 2/3
AGENT_DEFAULT_BACKEND = "openrouter"
AGENT_DEFAULT_MODEL = "google/gemini-3.8-flash"
BACKEND_LABELS = {
    "api": "Anthropic API",
    "openrouter": "OpenRouter",
    "openai_compatible": "第三方 OpenAI 兼容 API",
    "cli": "本机 claude CLI",
    "ollama": "本地 Ollama",
}
SUMMARY_LENGTHS = ("short", "medium", "long")
# 访问 YouTube 时借用哪个浏览器里的登录状态（cookies），空 = 不借用
COOKIE_BROWSERS = ("chrome", "safari", "firefox", "edge", "brave", "chromium")
# GitHub 同步：空 = 只在设置页手动点同步；after_task = 任务跑完自动同步
SYNC_AUTO = ("after_task",)
REMOTE_TASKS = ("manual", "auto")
REMOTE_TASKS_MINUTES = ("5", "15", "30", "60")
# git 仓库地址：git@host:owner/repo(.git)、ssh://git@host/…、https://host/owner/repo(.git)
_GIT_URL_RE = re.compile(r"^(?:git@[\w.-]+:[\w.-]+/[\w.-]+|ssh://git@[\w.-]+(?::\d+)?/[\w.-]+/[\w.-]+"
                         r"|https://[\w.-]+/[\w.-]+/[\w.-]+)/?$")
SPEECH_LANG_MODES = ("bilingual", "zh", "original", "separate")
# 语音识别后端（决定 12）：项目里不跑识别模型，只调 API。空 = 没配置：没有字幕的条目留在「等转写」。
# asr_server = 独立运行的 Qwen3-ASR 识别服务（POST /transcribe + GET /jobs/{id}）；
# openai_audio = 通用 /v1/audio/transcriptions
ASR_BACKENDS = ("asr_server", "openai_audio")
ASR_BACKEND_LABELS = {
    "asr_server": "Qwen3-ASR 识别服务（独立运行的 HTTP 服务）",
    "openai_audio": "通用音频转写 API（/v1/audio/transcriptions）",
}
# T3 之前的本机识别子进程。设置文件里还存着它时按「没配置」处理，并提示改选识别服务
LEGACY_LOCAL_ASR_BACKEND = "local_cli"
LEGACY_LOCAL_ASR_NOTE = ("本机语音识别已经去掉（项目里不再跑识别模型），按「没配置」处理；"
                         "请在「语音识别」选一个识别服务并填好地址和 API Key")
ASR_NOT_CONFIGURED_HINT = ("还没选识别服务：没有字幕的条目会一直留在「等转写」。"
                           "在本机或别的机器上启动 Qwen3-ASR 识别服务，或用云端的音频转写 API（如 Groq），"
                           "在这里选好后端、填地址，再配好 API Key")
DEFAULT_ASR_SERVER_BASE = "http://127.0.0.1:8765"
# 这几个后端的 API Base 可以有默认值；OpenRouter 用官方地址就好，不单独存
API_BASE_BACKENDS = ("openai_compatible", "ollama")
# 各模块的输出目录
OUTPUT_MODULES = ("summit", "podcast", "track", "notes")

MAX_PATH_LEN = 1024
MAX_MODEL_LEN = 200
MAX_TRANSCRIPT_CHARS_LIMIT = 10_000_000
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8})*$")


class SettingsError(ValueError):
    """保存的内容不合规。errors 是 {字段路径: 原因}。"""

    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("；".join(f"{k}：{v}" for k, v in errors.items()))


def builtin() -> dict:
    """全空的一份设置：每一项都"没设，用内置默认"。"""
    return {
        "version": CURRENT_VERSION,
        "storage": {
            "vault_root": "",
            "summit_output_dir": "",
            "podcast_output_dir": "",
            "track_output_dir": "",
            "notes_output_dir": "",
        },
        "ai": {
            "backend": "",
            "models": {b: "" for b in BACKENDS},
            # 总结用的模型（大会/节目总结、简报、笔记洞察成文）也按后端各存一份：
            # 模型名的写法跟着后端走，切了后端还用另一家的写法会调用失败
            "overall_models": {b: "" for b in BACKENDS},
            # 高质量摘要用的模型（文章点「重写摘要」写的详细摘要）：先用这个，空的用总结模型，再空用逐条的
            "quality_models": {b: "" for b in BACKENDS},
            "summary_length": "",
            # Spark 智能体用的模型（后端 + 模型名）：都空 = 内置默认（见 AGENT_DEFAULT_*）
            "agent_backend": "",
            "agent_model": "",
            "speech_lang_mode": "",
            "lang_prefs": "",
            "max_transcript_chars": None,
            "api_bases": {b: "" for b in API_BASE_BACKENDS},
        },
        "youtube": {
            "cookies_browser": "",
        },
        # 语音识别（没有字幕时转写音频；API Key 存 ~/.spark/keys/，不写进本文件）
        "asr": {
            "backend": "",
            "api_base": "",
            "model": "",
            "allow_cloud_upload": False,
            # 有「等转写」的条目时自动开始转写批次（决定 12）；默认关，由用户在小结页手动开始
            "auto_transcribe": False,
        },
        # 把笔记库里 Spark 的产物推到 GitHub（core/github_sync.py）
        "sync": {
            "github_repo": "",
            "auto": "",
            # 手机上添加的任务（同步仓库里带 spark-task 标签的 Issue，见 core/remote_tasks.py）：
            # 空 = 不接；manual = 只在设置页手动检查；auto = 每 remote_tasks_minutes 分钟检查一次
            "remote_tasks": "",
            "remote_tasks_minutes": "",
        },
        # 设备入口（core/api_v1/device.py，决定 8）：局域网、TLS、只有 /api/v1/。默认关，改了要重启服务
        "device_entry": {
            "enabled": False,
        },
        # 公共服务器（core/public_link.py，v0.8）：地址和邮箱；密码只存本机钥匙串，不写进本文件。
        # url 空 = 没连，行为跟没有这个功能一样。count_highlights：把我的划线计入别人看到的「N 人划过」
        "public_server": {
            "url": "",
            "email": "",
            "count_highlights": True,
        },
    }


def settings_path(environ=None) -> str:
    """SPARK_SETTINGS_FILE > $SPARK_HOME/settings.json > ~/.spark/settings.json（core/paths 说明了先后）。
    environ 只给测试用：传字典就按它推导，不碰进程级环境变量。"""
    if environ is None:
        environ = os.environ
    env = environ.get(SETTINGS_ENV)
    if env:
        return os.path.expanduser(env)
    from core import paths
    return os.path.join(paths.spark_home(environ), "settings.json")


# 浏览器导出的 YouTube cookies 文件（Netscape cookies.txt 格式），放在 settings.json 旁边。
# macOS 新版本默认不让别的程序读浏览器的数据目录（Firefox / Chrome 都是 Operation not
# permitted），直接借用浏览器登录状态基本读不到；导出成文件就绕开了这一层，且优先于浏览器设置。
YOUTUBE_COOKIES_FILENAME = "youtube-cookies.txt"


def youtube_cookies_path() -> str:
    return os.path.join(os.path.dirname(settings_path()), YOUTUBE_COOKIES_FILENAME)


def youtube_cookies_file() -> tuple[str, str]:
    """(能用的 cookies 文件路径, 不能用的原因)。没放文件返回 ("", "")；文件在但不对返回 ("", 原因)。
    只看格式和有没有 youtube.com 的条目，不读也不返回 cookie 的值。"""
    path = youtube_cookies_path()
    if not os.path.isfile(path):
        return "", ""
    try:
        # 文件里是登录凭据：别的账号能读就收紧成只有自己能读
        if os.stat(path).st_mode & 0o077:
            os.chmod(path, 0o600)
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as e:
        return "", f"读不了 {path}：{e.strerror or e}"
    youtube = 0
    for line in lines:
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            return "", f"{path} 不是浏览器导出的 cookies.txt 格式（每行应该是 7 列、用 Tab 分隔）"
        if parts[0].lstrip(".").endswith("youtube.com"):
            youtube += 1
    if not youtube:
        return "", f"{path} 里没有 youtube.com 的 cookies：导出时要先打开 YouTube 页面再导出"
    return path, ""


# ---------------------------------------------------------------- 校验

def _clean_path(value, field: str, errors: dict) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        errors[field] = "应该是文本"
        return ""
    v = value.strip()
    if not v:
        return ""
    if len(v) > MAX_PATH_LEN or any(c in v for c in "\0\n\r"):
        errors[field] = "路径不合规"
        return ""
    if not (v.startswith("/") or v == "~" or v.startswith("~/")):
        errors[field] = "请填绝对路径（以 / 开头）或以 ~/ 开头的路径"
        return ""
    expanded = os.path.normpath(os.path.expanduser(v))
    if expanded == os.sep or expanded == os.path.normpath(os.path.expanduser("~")):
        errors[field] = "不能直接用根目录或家目录"
        return ""
    if ".." in v.replace("\\", "/").split("/"):
        errors[field] = "路径里不要带 ..，请写成完整路径"
        return ""
    return v.rstrip("/") or v


def _clean_choice(value, choices, field: str, errors: dict) -> str:
    if value in (None, ""):
        return ""
    if value not in choices:
        errors[field] = f"只能是 {' / '.join(choices)} 之一"
        return ""
    return value


def _clean_text(value, field: str, errors: dict, max_len: int = MAX_MODEL_LEN) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        errors[field] = "应该是文本"
        return ""
    v = value.strip()
    if len(v) > max_len or any(c in v for c in "\0\n\r"):
        errors[field] = "内容不合规"
        return ""
    return v


def _clean_url(value, field: str, errors: dict) -> str:
    v = _clean_text(value, field, errors, MAX_PATH_LEN)
    if v and not re.match(r"^https?://[^\s/]+", v):
        errors[field] = "请填 http:// 或 https:// 开头的地址"
        return ""
    return v


def _clean_git_url(value, field: str, errors: dict) -> str:
    v = _clean_text(value, field, errors, MAX_PATH_LEN)
    if not v:
        return v
    if v.startswith("https://") and "@" in v.split("/", 3)[2]:
        errors[field] = "地址里不要带账号或 token：登录交给本机 git（SSH key 或钥匙串）"
        return ""
    if not _GIT_URL_RE.match(v):
        errors[field] = "请填仓库地址，例如 git@github.com:用户名/仓库名.git 或 https://github.com/用户名/仓库名"
        return ""
    return v


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_PUBLIC_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,200}$")


def _clean_public_url(value, field: str, errors: dict) -> str:
    """公共服务器地址：只许 https://主机[:端口]；本机（127.0.0.1、localhost）测试可以用 http。
    不带账号密码、路径、参数。返回去掉末尾斜杠的地址。"""
    v = _clean_text(value, field, errors, MAX_PATH_LEN)
    if not v:
        return v
    m = re.match(r"^(https?)://([^/?#@\s]+)/?$", v, re.I)
    if not m:
        errors[field] = "请填 https:// 开头的服务器地址，只要主机名（可带端口），不要带账号、路径或参数"
        return ""
    scheme, host = m.group(1).lower(), m.group(2).lower()
    bare = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if scheme == "http" and bare not in _LOCAL_HOSTS:
        errors[field] = "公共服务器必须用 https（只有本机 127.0.0.1、localhost 测试可以用 http）"
        return ""
    if not re.match(r"^[a-z0-9.\-]+(:\d{1,5})?$|^\[::1\](:\d{1,5})?$", host):
        errors[field] = "服务器地址里的主机名不合规"
        return ""
    return f"{scheme}://{host}"


def _clean_public_email(value, field: str, errors: dict) -> str:
    v = _clean_text(value, field, errors, 300)
    if v and not _PUBLIC_EMAIL_RE.match(v):
        errors[field] = "邮箱格式不对（只支持英文字母、数字和 . _ % + - ）"
        return ""
    return v


def _clean_lang(value, field: str, errors: dict) -> str:
    v = _clean_text(value, field, errors, 40)
    if v and not _LANG_RE.match(v):
        errors[field] = "请填语言代码，例如 en、zh-Hans、ja"
        return ""
    return v


def _clean_int(value, field: str, errors: dict):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        errors[field] = "应该是整数"
        return None
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        errors[field] = "应该是整数（0 表示不限制）"
        return None
    if n < 0 or n > MAX_TRANSCRIPT_CHARS_LIMIT:
        errors[field] = f"应该在 0 到 {MAX_TRANSCRIPT_CHARS_LIMIT} 之间"
        return None
    return n


def _clean_bool(value, field: str, errors: dict) -> bool:
    if value in (None, ""):
        return False
    if isinstance(value, bool):
        return value
    errors[field] = "应该是布尔值（true 或 false）"
    return False


def _check_keys(section: dict, allowed, prefix: str, errors: dict) -> None:
    for k in section:
        if k not in allowed:
            errors[f"{prefix}{k}"] = "不认识的设置项"


def _normalize(data: dict, errors: dict) -> dict:
    """把一份（可能不完整的）设置整理成完整结构；不合规的项记进 errors 并按"没设"处理。"""
    out = builtin()
    if not isinstance(data, dict):
        errors["settings"] = "应该是一个对象"
        return out
    _check_keys(data, ("version", "storage", "ai", "youtube", "asr", "sync", "device_entry", "public_server"), "", errors)

    storage = data.get("storage") or {}
    if not isinstance(storage, dict):
        errors["storage"] = "应该是一个对象"
        storage = {}
    _check_keys(storage, out["storage"].keys(), "storage.", errors)
    for k in out["storage"]:
        out["storage"][k] = _clean_path(storage.get(k), f"storage.{k}", errors)

    ai = data.get("ai") or {}
    if not isinstance(ai, dict):
        errors["ai"] = "应该是一个对象"
        ai = {}
    # 老设置只有一个 overall_model（不分后端）：读进来归到当时的默认后端（没设就是 Anthropic API）
    ai = dict(ai)
    legacy_overall = ai.pop("overall_model", None)
    _check_keys(ai, out["ai"].keys(), "ai.", errors)
    o = out["ai"]
    o["backend"] = _clean_choice(ai.get("backend"), BACKENDS, "ai.backend", errors)
    models = ai.get("models") or {}
    if not isinstance(models, dict):
        errors["ai.models"] = "应该是一个对象"
        models = {}
    _check_keys(models, BACKENDS, "ai.models.", errors)
    for b in BACKENDS:
        o["models"][b] = _clean_text(models.get(b), f"ai.models.{b}", errors)
    overall = ai.get("overall_models") or {}
    if not isinstance(overall, dict):
        errors["ai.overall_models"] = "应该是一个对象"
        overall = {}
    _check_keys(overall, BACKENDS, "ai.overall_models.", errors)
    for b in BACKENDS:
        o["overall_models"][b] = _clean_text(overall.get(b), f"ai.overall_models.{b}", errors)
    quality = ai.get("quality_models") or {}
    if not isinstance(quality, dict):
        errors["ai.quality_models"] = "应该是一个对象"
        quality = {}
    _check_keys(quality, BACKENDS, "ai.quality_models.", errors)
    for b in BACKENDS:
        o["quality_models"][b] = _clean_text(quality.get(b), f"ai.quality_models.{b}", errors)
    legacy = _clean_text(legacy_overall, "ai.overall_model", errors)
    if legacy and not o["overall_models"][o["backend"] or "api"]:
        o["overall_models"][o["backend"] or "api"] = legacy
    o["summary_length"] = _clean_choice(ai.get("summary_length"), SUMMARY_LENGTHS, "ai.summary_length", errors)
    o["agent_backend"] = _clean_choice(ai.get("agent_backend"), BACKENDS, "ai.agent_backend", errors)
    o["agent_model"] = _clean_text(ai.get("agent_model"), "ai.agent_model", errors)
    o["speech_lang_mode"] = _clean_choice(ai.get("speech_lang_mode"), SPEECH_LANG_MODES,
                                          "ai.speech_lang_mode", errors)
    o["lang_prefs"] = _clean_lang(ai.get("lang_prefs"), "ai.lang_prefs", errors)
    o["max_transcript_chars"] = _clean_int(ai.get("max_transcript_chars"), "ai.max_transcript_chars", errors)
    bases = ai.get("api_bases") or {}
    if not isinstance(bases, dict):
        errors["ai.api_bases"] = "应该是一个对象"
        bases = {}
    _check_keys(bases, API_BASE_BACKENDS, "ai.api_bases.", errors)
    for b in API_BASE_BACKENDS:
        o["api_bases"][b] = _clean_url(bases.get(b), f"ai.api_bases.{b}", errors)

    yt = data.get("youtube") or {}
    if not isinstance(yt, dict):
        errors["youtube"] = "应该是一个对象"
        yt = {}
    _check_keys(yt, out["youtube"].keys(), "youtube.", errors)
    out["youtube"]["cookies_browser"] = _clean_choice(yt.get("cookies_browser"), COOKIE_BROWSERS,
                                                      "youtube.cookies_browser", errors)

    asr = data.get("asr") or {}
    if not isinstance(asr, dict):
        errors["asr"] = "应该是一个对象"
        asr = {}
    _check_keys(asr, out["asr"].keys(), "asr.", errors)
    if asr.get("backend") == LEGACY_LOCAL_ASR_BACKEND:
        errors["asr.backend"] = LEGACY_LOCAL_ASR_NOTE
        out["asr"]["backend"] = ""
    else:
        out["asr"]["backend"] = _clean_choice(asr.get("backend"), ASR_BACKENDS, "asr.backend", errors)
    out["asr"]["api_base"] = _clean_url(asr.get("api_base"), "asr.api_base", errors)
    out["asr"]["model"] = _clean_text(asr.get("model"), "asr.model", errors)
    out["asr"]["allow_cloud_upload"] = _clean_bool(asr.get("allow_cloud_upload"), "asr.allow_cloud_upload", errors)
    out["asr"]["auto_transcribe"] = _clean_bool(asr.get("auto_transcribe"), "asr.auto_transcribe", errors)

    sync = data.get("sync") or {}
    if not isinstance(sync, dict):
        errors["sync"] = "应该是一个对象"
        sync = {}
    _check_keys(sync, out["sync"].keys(), "sync.", errors)
    out["sync"]["github_repo"] = _clean_git_url(sync.get("github_repo"), "sync.github_repo", errors)
    out["sync"]["auto"] = _clean_choice(sync.get("auto"), SYNC_AUTO, "sync.auto", errors)
    out["sync"]["remote_tasks"] = _clean_choice(sync.get("remote_tasks"), REMOTE_TASKS, "sync.remote_tasks", errors)
    minutes = sync.get("remote_tasks_minutes")
    out["sync"]["remote_tasks_minutes"] = _clean_choice(str(minutes) if isinstance(minutes, int) else minutes,
                                                        REMOTE_TASKS_MINUTES, "sync.remote_tasks_minutes", errors)

    de = data.get("device_entry") or {}
    if not isinstance(de, dict):
        errors["device_entry"] = "应该是一个对象"
        de = {}
    _check_keys(de, out["device_entry"].keys(), "device_entry.", errors)
    out["device_entry"]["enabled"] = _clean_bool(de.get("enabled"), "device_entry.enabled", errors)

    ps = data.get("public_server") or {}
    if not isinstance(ps, dict):
        errors["public_server"] = "应该是一个对象"
        ps = {}
    _check_keys(ps, out["public_server"].keys(), "public_server.", errors)
    out["public_server"]["url"] = _clean_public_url(ps.get("url"), "public_server.url", errors)
    out["public_server"]["email"] = _clean_public_email(ps.get("email"), "public_server.email", errors)
    ch = ps.get("count_highlights")
    # 没写 = 默认开（不能走 _clean_bool：它把没写当成 False，别处的部分保存会把这项悄悄关掉）
    out["public_server"]["count_highlights"] = True if ch in (None, "") else _clean_bool(ch, "public_server.count_highlights", errors)
    return out


def validate(data: dict) -> dict:
    """校验一份完整或部分的设置，返回整理好的完整结构；有问题就抛 SettingsError。"""
    errors: dict[str, str] = {}
    out = _normalize(data, errors)
    if errors:
        raise SettingsError(errors)
    return out


# ---------------------------------------------------------------- 版本迁移

def _migrate_0_to_1(data: dict) -> dict:
    """没有 version 字段的老格式（平铺的 key，从没正式发布过，留着这条路）：
    vault_root / *_output_dir 归到 storage，其余归到 ai。"""
    base = builtin()
    storage, ai = {}, {}
    for k, v in data.items():
        if k in base["storage"]:
            storage[k] = v
        elif k in base["ai"]:
            ai[k] = v
        elif k in ("storage", "ai") and isinstance(v, dict):
            (storage if k == "storage" else ai).update(v)
    return {"version": 1, "storage": storage, "ai": ai}


# 从第 n 版升到第 n+1 版。以后改结构就在这里加一条，读的时候按顺序一路升上来。
MIGRATIONS = {0: _migrate_0_to_1}


def migrate(data) -> tuple[dict, list[str]]:
    """把读到的任意版本升到当前版本。返回 (整理好的设置, 提示)。"""
    notes: list[str] = []
    if not isinstance(data, dict):
        return builtin(), ["设置文件内容不是对象，已按默认值处理"]
    version = data.get("version", 0)
    if not isinstance(version, int) or version < 0:
        notes.append("设置文件的版本号不对，按老格式读")
        version = 0
    if version > CURRENT_VERSION:
        notes.append(f"设置文件是更新版本（v{version}）写的，只读出了认识的部分；在这里保存会按 v{CURRENT_VERSION} 写回")
        data = {k: data[k] for k in ("storage", "ai", "youtube", "asr", "sync") if k in data}
        version = CURRENT_VERSION
    while version < CURRENT_VERSION:
        data = MIGRATIONS[version](data)
        version += 1
    errors: dict[str, str] = {}
    # 文件里多出来的/不合规的项：按"没设"处理，不因为一项写坏了整个设置都不认
    out = _normalize(data, errors)
    if errors:
        notes.append("设置文件里有几项不合规，已按默认值处理：" + "；".join(f"{k}（{v}）" for k, v in errors.items()))
    return out, notes


# ---------------------------------------------------------------- 读写

_LOCK = threading.Lock()
_CACHE: dict = {"key": None, "value": None, "notes": []}


def _file_key(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return (path, None)
    return (path, st.st_mtime_ns, st.st_size)


def _read(path: str) -> tuple[dict, list[str], bool, bool]:
    """返回 (设置, 提示, 文件是否存在, 文件是否坏了)。读不出来也不抛错——设置坏了
    不能让所有 app 起不来。"""
    if not os.path.exists(path):
        return builtin(), [], False, False
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        return builtin(), [f"设置文件读不出来（{e.__class__.__name__}），已按默认值处理；保存时会先把坏文件另存一份"], True, True
    value, notes = migrate(raw)
    return value, notes, True, False


def load_with_status() -> tuple[dict, dict]:
    """返回 (设置, {"path", "exists", "notes"})。按文件的修改时间缓存，频繁调用也不重复读盘。"""
    path = settings_path()
    key = _file_key(path)
    with _LOCK:
        if _CACHE["key"] != key:
            value, notes, exists, _broken = _read(path)
            _CACHE.update(key=key, value=value, notes=notes, exists=exists)
        return copy.deepcopy(_CACHE["value"]), {"path": path, "exists": _CACHE["exists"],
                                               "notes": list(_CACHE["notes"])}


def load() -> dict:
    return load_with_status()[0]


def _merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def save(patch: dict) -> dict:
    """把 patch（完整或部分的设置）合并进已保存的设置，校验后原子写回。返回写入后的设置。"""
    if not isinstance(patch, dict):
        raise SettingsError({"settings": "应该是一个对象"})
    patch = {k: v for k, v in patch.items() if k != "version"}
    # 先单独校验 patch：不认识的字段（比如想顺手塞个 api_key）直接拒绝
    errors: dict[str, str] = {}
    _normalize(patch, errors)
    if errors:
        raise SettingsError(errors)
    path = settings_path()
    with _LOCK:
        current, _notes, _exists, broken = _read(path)
        merged = validate(_merge(current, patch))
        merged["version"] = CURRENT_VERSION
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if broken:
            try:
                shutil.copy2(path, f"{path}.broken-{time.strftime('%Y%m%d-%H%M%S')}")
            except OSError:
                pass
        atomic.write_json(path, merged, indent=2)
        _CACHE["key"] = None
    return merged


# ---------------------------------------------------------------- 取值

def get(dotted: str):
    """保存的值；没设就是空串或 None。"""
    node = load()
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def pick(explicit, dotted: str, fallback):
    """任务上明确给的值 > 设置里保存的 > 内置默认。explicit 为 None 或空串算没给。"""
    if explicit not in (None, ""):
        return explicit
    saved = get(dotted)
    if saved not in (None, ""):
        return saved
    return fallback


def backend(app_default: str) -> str:
    return get("ai.backend") or app_default


def model_for(backend_name: str) -> str:
    return (get(f"ai.models.{backend_name}") or "") if backend_name in BACKENDS else ""


def output_dir(module: str, fallback: str = "") -> str:
    """某个模块的默认输出目录（已展开 ~）。设置里填了的照用户的。没填就按内置规则（_builtin_output_dir）。"""
    saved = get(f"storage.{module}_output_dir") if module in OUTPUT_MODULES else ""
    if saved:
        return os.path.expanduser(saved)
    return _builtin_output_dir(module, fallback)


def _builtin_output_dir(module: str, fallback: str = "") -> str:
    """内置默认：笔记洞察 → 笔记库/output（报告迁移后 Spark/报告/洞察分析）；其它 → 笔记库/Spark（库不在时退回 fallback）。
    Spark/ 是新布局（有 会议/ 或 播客/，core/layout.is_layered，每次现查）时，summit → Spark/会议、
    podcast → Spark/播客，新节目自动按类型进这两层（笔记库分层方案 §2.5）；track 仍是 Spark（下面再拼信息目录）。
    老布局照旧都是 Spark。"""
    from core import layout, output_layout, vault
    if module == "notes":
        # 没迁移：<库>/output（报告平铺）；迁移过：<库>/Spark/报告/洞察分析（core/output_layout）
        return output_layout.insight_root(vault.vault_root())
    base = vault.default_output_dir(fallback) if fallback else vault.spark_dir()
    if module in ("summit", "podcast"):
        return layout.default_show_root(base, "summit" if module == "summit" else "series")
    return base


# ---------------------------------------------------------------- 给设置页的说明

def _key_status() -> dict:
    """每个后端的 key 状态和来源。只说有没有、从哪来，绝不带 key 的内容。"""
    from core import keys
    out = {}
    for b in BACKENDS:
        provider = {"api": "anthropic", "openrouter": "openrouter"}.get(b)
        if provider:
            src = keys.source_of(provider)
            env_name = keys.ENV_VARS.get(provider, "")
            if src == "env":
                out[b] = {"set": True, "source": "env", "label": f"已设置（环境变量 {env_name}）"}
            elif src:
                out[b] = {"set": True, "source": "file", "label": f"已设置（本机 key 文件 {src}）"}
            else:
                out[b] = {"set": False, "source": "", "label":
                          f"未设置（可设环境变量 {env_name}，或把 key 存成 "
                          f"{keys.display_dir(provider)}/{provider}.key）"}
        elif b == "openai_compatible":
            out[b] = {"set": False, "source": "", "label": "每次在任务里填写，不保存"}
        elif b == "cli":
            found = shutil.which("claude") is not None
            out[b] = {"set": found, "source": "", "label":
                      "不需要 key（已检测到本机 claude CLI）" if found else "不需要 key（但没检测到本机 claude CLI）"}
        else:
            out[b] = {"set": True, "source": "", "label": "不需要 key"}
    return out


def _asr_key_status() -> dict:
    """语音识别 API 的 key 状态和来源，不带内容。"""
    from core import keys
    out = {}
    for b, provider in (("asr_server", "asr_server"), ("openai_audio", "asr")):
        src = keys.source_of(provider)
        env_name = keys.ENV_VARS.get(provider, "")
        if src == "env":
            out[b] = {"set": True, "source": "env", "label": f"已设置（环境变量 {env_name}）"}
        elif src:
            out[b] = {"set": True, "source": "file", "label": f"已设置（本机 key 文件 {src}）"}
        else:
            out[b] = {"set": False, "source": "", "label":
                      f"未设置（可设环境变量 {env_name}，或把 key 存成 "
                      f"{keys.display_dir(provider)}/{provider}.key）"}
    return out


def _ytdlp_key_status() -> dict:
    """本机 yt-dlp 下载服务（services/yt-dlp）的密钥状态，不带内容。同 ASR：只显示状态，key 存成 ~/.spark/keys/ytdlp.key（install.sh 放好）。"""
    from core import keys
    src = keys.source_of("ytdlp")
    env_name = keys.ENV_VARS["ytdlp"]
    if src == "env":
        return {"set": True, "source": "env", "label": f"已设置（环境变量 {env_name}）"}
    if src:
        return {"set": True, "source": "file", "label": f"已设置（本机 key 文件 {src}）"}
    return {"set": False, "source": "", "label":
            f"未设置（运行 services/yt-dlp/install.sh 会放好；或设环境变量 {env_name}，或把 key 存成 {keys.display_dir('ytdlp')}/ytdlp.key）"}


def describe() -> dict:
    """设置页用：保存的值、实际生效的值、来源（settings / env / default），以及 key 状态。"""
    from core import vault
    saved, status = load_with_status()
    fields: dict[str, dict] = {}

    env_vault = (os.environ.get("SPARK_VAULT") or "").strip()
    sv = saved["storage"]["vault_root"]
    fields["storage.vault_root"] = {
        "saved": sv,
        "value": vault.vault_root(),
        "default": vault.DEFAULT_VAULT,
        "source": "env" if env_vault else ("settings" if sv else "default"),
        "env_var": "SPARK_VAULT" if env_vault else "",
    }
    summit_fallback = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                   "apps", "summit", "output")
    for m in OUTPUT_MODULES:
        k = f"storage.{m}_output_dir"
        s = saved["storage"][f"{m}_output_dir"]
        builtin_value = _builtin_output_dir(m, summit_fallback)
        fields[k] = {"saved": s, "value": os.path.expanduser(s) if s else builtin_value,
                     "default": builtin_value, "source": "settings" if s else "default", "env_var": ""}

    ai = saved["ai"]
    builtin_ai = {
        "ai.backend": "（按 app：Summit / Podcast / 信息用 Anthropic API，笔记洞察用本机 claude CLI）",
        "ai.summary_length": "medium",
        "ai.agent_backend": f"（默认：{AGENT_DEFAULT_BACKEND}，没有 OpenRouter key 时用上面的默认后端）",
        "ai.agent_model": AGENT_DEFAULT_MODEL,
        "ai.speech_lang_mode": "bilingual",
        "ai.lang_prefs": "en",
        "ai.max_transcript_chars": "（按 app：Summit 系 120000，笔记洞察 100000）",
    }
    for k, d in builtin_ai.items():
        s = ai[k.split(".", 1)[1]]
        fields[k] = {"saved": s, "value": s if s not in ("", None) else d, "default": d,
                     "source": "settings" if s not in ("", None) else "default", "env_var": ""}
    for b in BACKENDS:
        s = ai["models"][b]
        fields[f"ai.models.{b}"] = {"saved": s, "value": s or "（按 app 自己的默认）", "default": "",
                                    "source": "settings" if s else "default", "env_var": ""}
    for b in BACKENDS:
        s = ai["overall_models"][b]
        fields[f"ai.overall_models.{b}"] = {"saved": s, "value": s or "（和逐条用的模型一致）", "default": "",
                                            "source": "settings" if s else "default", "env_var": ""}
    for b in BACKENDS:
        s = ai["quality_models"][b]
        fields[f"ai.quality_models.{b}"] = {"saved": s, "value": s or "（和总结用的模型一致）", "default": "",
                                            "source": "settings" if s else "default", "env_var": ""}
    for b in API_BASE_BACKENDS:
        s = ai["api_bases"][b]
        d = "http://localhost:11434" if b == "ollama" else ""
        fields[f"ai.api_bases.{b}"] = {"saved": s, "value": s or d, "default": d,
                                       "source": "settings" if s else "default", "env_var": ""}

    cb = saved["youtube"]["cookies_browser"]
    fields["youtube.cookies_browser"] = {"saved": cb, "value": cb or "（不借用）", "default": "",
                                         "source": "settings" if cb else "default", "env_var": ""}
    cookie_path, cookie_problem = youtube_cookies_file()

    asr = saved["asr"]
    ab = asr["backend"]
    fields["asr.backend"] = {"saved": ab, "value": ab, "default": "",
                             "source": "settings" if ab else "default", "env_var": "",
                             "hint": "" if ab else ASR_NOT_CONFIGURED_HINT}
    au = asr["api_base"]
    au_default = DEFAULT_ASR_SERVER_BASE if ab == "asr_server" else ""
    fields["asr.api_base"] = {"saved": au, "value": au or au_default, "default": au_default,
                              "source": "settings" if au else "default", "env_var": ""}
    am = asr["model"]
    fields["asr.model"] = {"saved": am, "value": am, "default": "",
                           "source": "settings" if am else "default", "env_var": ""}
    ac = bool(asr["allow_cloud_upload"])
    fields["asr.allow_cloud_upload"] = {"saved": ac, "value": ac, "default": False,
                                        "source": "settings" if ac else "default", "env_var": ""}

    sr = saved["sync"]["github_repo"]
    fields["sync.github_repo"] = {"saved": sr, "value": sr, "default": "", "source": "settings" if sr else "default",
                                  "env_var": ""}
    sa = saved["sync"]["auto"]
    rt = saved["sync"]["remote_tasks"]
    fields["sync.remote_tasks"] = {"saved": rt, "value": rt or "（不接）", "default": "",
                                   "source": "settings" if rt else "default", "env_var": ""}
    rm = saved["sync"]["remote_tasks_minutes"]
    fields["sync.remote_tasks_minutes"] = {"saved": rm, "value": rm or "15", "default": "15",
                                           "source": "settings" if rm else "default", "env_var": ""}
    fields["sync.auto"] = {"saved": sa, "value": sa or "（只手动同步）", "default": "",
                           "source": "settings" if sa else "default", "env_var": ""}
    de = bool(saved["device_entry"]["enabled"])
    fields["device_entry.enabled"] = {"saved": de, "value": de, "default": False,
                                      "source": "settings" if de else "default", "env_var": ""}

    return {
        "version": CURRENT_VERSION,
        "path": status["path"],
        "exists": status["exists"],
        "notes": status["notes"],
        "settings": saved,
        "fields": fields,
        "keys": _key_status(),
        "backends": [{"key": b, "label": BACKEND_LABELS[b]} for b in BACKENDS],
        "summary_lengths": list(SUMMARY_LENGTHS),
        "cookie_browsers": list(COOKIE_BROWSERS),
        "youtube_cookies_file": {"path": youtube_cookies_path(), "usable": bool(cookie_path),
                                 "problem": cookie_problem},
        "speech_lang_modes": list(SPEECH_LANG_MODES),
        "asr_backends": [{"key": b, "label": ASR_BACKEND_LABELS[b]} for b in ASR_BACKENDS],
        "asr_keys": _asr_key_status(),
        "ytdlp_key": _ytdlp_key_status(),
        "device_entry_status": _device_entry_status(),
    }


def _device_entry_status() -> dict | None:
    """设备入口这次进程里的状态和证书指纹（core/api_v1/device.status）。不含令牌和私钥。
    取不到（比如没装 flask 的环境）就给 None，设置页不显示状态。"""
    try:
        from core.api_v1 import device
        return device.status()
    except Exception:   # noqa: BLE001  状态只是显示用，取不到不能让设置页打不开
        return None


def app_defaults(app_backend: str, output_modules: tuple[str, ...], output_fallback: str = "") -> dict:
    """给各 app 的 /api/env 用：表单要预填的默认值，以及哪些项是"设置里明确存过的"
    （前端据此决定要不要让浏览器里记住的上次值盖过它）。"""
    s = load()
    ai = s["ai"]
    outputs = {m: output_dir(m, output_fallback) for m in output_modules}
    return {
        "backend": ai["backend"] or app_backend,
        "models": dict(ai["models"]),
        "overall_models": dict(ai["overall_models"]),
        "quality_models": dict(ai["quality_models"]),
        "summary_length": ai["summary_length"] or "medium",
        "agent_backend": ai["agent_backend"],
        "agent_model": ai["agent_model"],
        "speech_lang_mode": ai["speech_lang_mode"] or "bilingual",
        "lang_prefs": ai["lang_prefs"] or "en",
        "max_transcript_chars": ai["max_transcript_chars"],
        "api_bases": dict(ai["api_bases"]),
        "output_dirs": outputs,
        "from_settings": {
            "vault_root": bool(s["storage"]["vault_root"]) and not os.environ.get("SPARK_VAULT"),
            "backend": bool(ai["backend"]),
            "models": {b: bool(v) for b, v in ai["models"].items()},
            "overall_models": {b: bool(v) for b, v in ai["overall_models"].items()},
            "quality_models": {b: bool(v) for b, v in ai["quality_models"].items()},
            "summary_length": bool(ai["summary_length"]),
            "agent_backend": bool(ai["agent_backend"]),
            "agent_model": bool(ai["agent_model"]),
            "speech_lang_mode": bool(ai["speech_lang_mode"]),
            "lang_prefs": bool(ai["lang_prefs"]),
            "max_transcript_chars": ai["max_transcript_chars"] is not None,
            "api_bases": {b: bool(v) for b, v in ai["api_bases"].items()},
            "output_dirs": {m: bool(s["storage"][f"{m}_output_dir"]) for m in output_modules},
        },
    }
