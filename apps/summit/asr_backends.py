"""语音识别 API 后端（决定 12 / T1、T3）。项目里不跑识别模型，只调 API：
- asr_server：对接独立运行的 Qwen3-ASR 识别服务（异步 POST /transcribe + GET /jobs/{id}）
- openai_audio：对接通用 `/v1/audio/transcriptions` 接口（支持 Groq / OpenAI 等，含长音频分块、
  时间戳绝对偏移拼接、块级缓存与重试）

没选后端（backend 为空）时识别不可用，没有字幕的条目留在「等转写」。
本模块纯标准库实现，不导入任何模型库。音频外发默认关闭：目标地址不是回环地址时，
必须先在设置里开启 asr.allow_cloud_upload。

配置从哪来：只有 current_config() 读全局设置和钥匙（core.settings、core.keys）。transcribe_asr_server、
transcribe_openai_audio、label(cfg)、unavailable_reason 都只吃调用方给的 ASRConfig；调用方自己组一份
（比如云端从自己的配置和环境变量组）交下去时，这里不读设置、钥匙文件和钥匙的环境变量。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import wave
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

from core import atomic
from core import keys as core_keys
from core import settings as core_settings
from core.llm import Stopped
from core.user_agent import SPARK_UA

POLL_SECONDS = 1.0
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = (2.0, 5.0, 10.0)
HTTP_CHUNK_TIMEOUT = 300.0
SUBMIT_TIMEOUT = 30.0                  # POST /transcribe 的单次读写超时：停止请求最迟约 30 秒内被发现
SUBMIT_RETRY_STATUSES = (429, 503)     # 上传可能已被服务端接收时，只有这两种明确「没收」的状态才重试
MAX_CHUNK_BYTES = 24 * 1024 * 1024     # 留 1 MB 余量给 multipart 表单头（适配 25 MB 限制）
MAX_CHUNK_SECONDS = 600.0              # 16 kHz 单声道 16-bit WAV 约 1.92 MB/分钟，10 分钟约 19.2 MB
CHUNK_OVERLAP_SECONDS = 1.0
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)")

StopFlag = Optional[Callable[[], bool]]


@dataclass(frozen=True)
class ASRConfig:
    backend: str               # ""（没配置）| "asr_server" | "openai_audio"
    api_base: str
    model: str
    api_key: str = field(repr=False)
    allow_cloud_upload: bool = False


def is_local_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    if "://" not in raw:
        raw = "http://" + raw
    try:
        host = (urlsplit(raw).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK


def host_of(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
    except ValueError:
        return ""
    if not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port is not None else host


def _enforce_upload_policy(cfg: ASRConfig) -> None:
    if not is_local_url(cfg.api_base) and not cfg.allow_cloud_upload:
        raise RuntimeError(
            f"音频外发默认关闭：当前识别地址指向 {host_of(cfg.api_base) or cfg.api_base}，"
            "请在设置页「语音识别」勾选允许音频外发后再使用"
        )


def current_config() -> ASRConfig:
    """从全局设置与 key 文件读取当前生效的语音识别配置。"""
    s = core_settings.load()
    asr = s.get("asr") or {}
    backend = (asr.get("backend") or "").strip()
    if backend not in core_settings.ASR_BACKENDS:
        backend = ""      # 没配置；core.settings 已把旧的本机识别值（local_cli）读成空
    api_base = (asr.get("api_base") or "").strip()
    if backend == "asr_server" and not api_base:
        api_base = core_settings.DEFAULT_ASR_SERVER_BASE
    model = (asr.get("model") or "").strip()
    allow_cloud = bool(asr.get("allow_cloud_upload"))
    provider = {"asr_server": "asr_server", "openai_audio": "asr"}.get(backend, "")
    api_key = core_keys.resolve(provider) if provider else ""
    return ASRConfig(
        backend=backend,
        api_base=api_base.rstrip("/"),
        model=model,
        api_key=api_key,
        allow_cloud_upload=allow_cloud,
    )


NO_MODEL_TEXT = "未注明模型"
NOT_CONFIGURED = ("没有配置语音识别（项目里不跑识别模型）：请在设置页「语音识别」选一个识别服务，"
                  "填好地址和 API Key；配好之前，没有字幕的条目留在「等转写」")


def model_from_tag(tag: str) -> str:
    """缓存里的 model 字段形如 "asr_server:Qwen/Qwen3-ASR-1.7B"；取冒号后的模型名，没有或是占位值返回空串。"""
    name = (tag or "").split(":", 1)[1].strip() if ":" in (tag or "") else ""
    return "" if name in ("", "server-default") else name


def source_text(backend: str, model: str = "") -> tuple[str, str]:
    """转写稿「字幕来源」用的 (方式, 模型标签)。只描述那份转写实际用的后端，不含主机、端口或地址。
    T3 之前本机识别的稿子（local_cli 或没写后端）保持原有措辞；API 后端不写「本地」。"""
    if backend == "asr_server":
        return "用语音识别服务识别", model or NO_MODEL_TEXT
    if backend == "openai_audio":
        return "用云端语音识别", model or NO_MODEL_TEXT
    return "本地语音识别", "Qwen3-ASR 1.7B"


def label(cfg: Optional[ASRConfig] = None) -> str:
    """设置页和日志用的模型标签（不含主机、端口或地址）。"""
    cfg = cfg or current_config()
    if cfg.backend == "asr_server":
        return NO_MODEL_TEXT      # asr_server 的模型由服务启动参数决定，设置里的模型名不生效
    if cfg.backend == "openai_audio":
        return cfg.model or NO_MODEL_TEXT
    return "未配置语音识别"


def unavailable_reason(cfg: ASRConfig, *, ffmpeg: str) -> str:
    """校验 API 后端配置是否齐全；可用返回空串，不可用返回原因。"""
    if not cfg.backend:
        return NOT_CONFIGURED
    if not ffmpeg:
        return "没有 ffmpeg（pip install imageio-ffmpeg，或用 Homebrew 装 ffmpeg）"
    if cfg.backend == "asr_server":
        if not cfg.api_base:
            return "未配置 Qwen3-ASR 识别服务的地址（请在设置页「语音识别」填写）"
        if not is_local_url(cfg.api_base) and not cfg.allow_cloud_upload:
            return (f"音频外发默认关闭：当前识别地址指向 {host_of(cfg.api_base)}，"
                    "请在设置页「语音识别」勾选允许音频外发后再使用")
        if not cfg.api_key:
            return ("未配置 Qwen3-ASR 识别服务的 API Key（请设环境变量 SPARK_ASR_SERVER_API_KEY，"
                    f"或写入 {core_keys.display_dir('asr_server')}/asr_server.key）")
        return ""
    if cfg.backend == "openai_audio":
        if not cfg.api_base:
            return "未配置音频转写 API 地址（请在设置页「语音识别」填写）"
        if not cfg.model:
            return "未配置音频转写模型名（请在设置页「语音识别」填写，例如 whisper-large-v3-turbo）"
        if not is_local_url(cfg.api_base) and not cfg.allow_cloud_upload:
            return (f"音频外发默认关闭：当前识别地址指向 {host_of(cfg.api_base)}，"
                    "请在设置页「语音识别」勾选允许音频外发后再使用")
        if not cfg.api_key:
            return ("未配置音频转写 API Key（请设环境变量 SPARK_ASR_API_KEY，"
                    f"或写入 {core_keys.display_dir('asr')}/asr.key）")
        return ""
    return f"不支持的语音识别后端：{cfg.backend}"


# ---------------------------------------------------------------- VTT / 时间戳工具

def fmt_vtt_ts(seconds: float) -> str:
    ms = max(0, int(round(float(seconds) * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _join_tokens(tokens: list[str]) -> str:
    out = ""
    for raw in tokens:
        t = (raw or "").strip()
        if not t:
            continue
        if out and not (_CJK_RE.match(t[:1]) or _CJK_RE.search(out[-1:])):
            out += " "
        out += t
    return out


def group_word_segments(
    segments: list[dict],
    *,
    pause_sec: float = 0.8,
    max_duration: float = 10.0,
    max_words: int = 18,
    max_cjk_chars: int = 32,
) -> list[tuple[str, str]]:
    """把词级时间戳列表 [{"text", "start", "end"}, ...] 聚合成自然字幕条 [(timing, text), ...]。"""
    cues: list[tuple[str, str]] = []
    buf: list[str] = []
    start = 0.0
    end = 0.0
    word_count = 0
    cjk_count = 0

    def flush() -> None:
        nonlocal buf, word_count, cjk_count
        body = _join_tokens(buf).strip()
        if body:
            cues.append((f"{fmt_vtt_ts(start)} --> {fmt_vtt_ts(max(end, start))}", body))
        buf = []
        word_count = 0
        cjk_count = 0

    for item in segments:
        text = str(item.get("text") or item.get("word") or "").strip()
        if not text:
            continue
        s = float(item.get("start") or 0.0)
        e = float(item.get("end") or s)
        if buf:
            gap = s - end
            too_long = (e - start) >= max_duration
            too_many = word_count >= max_words or cjk_count >= max_cjk_chars
            if gap >= pause_sec or too_long or too_many:
                flush()
        if not buf:
            start = s
        buf.append(text)
        end = max(end, e)
        cjk_in_tok = len(_CJK_RE.findall(text))
        cjk_count += cjk_in_tok
        if cjk_in_tok == 0:
            word_count += 1
        if text.endswith(("。", "！", "？", ".", "!", "?")):
            flush()
    flush()
    return cues


def _cues_from_segments(segments: list[dict], *, offset: float = 0.0) -> list[tuple[float, float, str]]:
    out: list[tuple[float, float, str]] = []
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        s = max(0.0, float(seg.get("start") or 0.0) + offset)
        e = max(s, float(seg.get("end") or s - offset) + offset)
        out.append((s, e, text))
    return out


# ---------------------------------------------------------------- HTTP / Multipart 工具

def _sleep_check(seconds: float, stop_flag: StopFlag) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if stop_flag and stop_flag():
            raise Stopped("用户停止了任务")
        rem = deadline - time.monotonic()
        if rem <= 0:
            return
        time.sleep(min(0.2, rem))


def _encode_multipart(fields: list[tuple[str, str]], files: list[tuple[str, str, str, bytes]]) -> tuple[bytes, str]:
    boundary = f"----SparkASR{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for name, filename, content_type, data in files:
        safe_name = os.path.basename(filename).replace('"', "_")
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        )
        parts.append(data)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止自动跟随 HTTP 重定向，防止绕过音频外发门禁或向外部主机泄露 Authorization。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"拒绝自动重定向到 {host_of(newurl) or '其他地址'}", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = HTTP_CHUNK_TIMEOUT,
    stop_flag: StopFlag = None,
    retry_statuses: Optional[tuple[int, ...]] = None,
    retry_network: bool = True,
) -> dict:
    """发 HTTP 请求并解析 JSON；禁止自动重定向，错误文本绝不带 Authorization。
    默认对 429/5xx/瞬断做退避重试。retry_statuses 给定时只重试这些状态码；
    retry_network=False 时连接错误、超时不重试（上传可能已被服务端接收，重试会产生重复任务）。"""
    last_err = ""
    for attempt in range(RETRY_ATTEMPTS):
        if stop_flag and stop_flag():
            raise Stopped("用户停止了任务")
        req = urllib.request.Request(url, data=body, method=method, headers={**(headers or {}), "User-Agent": SPARK_UA})
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                if not isinstance(parsed, dict):
                    raise RuntimeError("语音识别接口返回了非 JSON 对象")
                return parsed
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                if e.fp is not None:
                    detail = e.read().decode("utf-8", errors="replace")[:400]
            except (OSError, ValueError, AttributeError):
                detail = ""
            finally:
                try:
                    e.close()
                except Exception:  # noqa: BLE001
                    pass
            reason = str(getattr(e, "reason", "") or "").strip()
            msg_body = f"{reason}：{detail}".strip("：") if (300 <= e.code <= 399 or not detail) else detail
            last_err = f"HTTP {e.code}：{msg_body}" if msg_body else f"HTTP {e.code}"
            if retry_statuses is not None:
                retryable = e.code in retry_statuses
            else:
                retryable = e.code == 429 or 500 <= e.code <= 599
            if not retryable or attempt == RETRY_ATTEMPTS - 1:
                raise RuntimeError(f"语音识别接口请求失败（{last_err}）") from e
            wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
            ra = (e.headers.get("Retry-After") or "").strip() if e.headers else ""
            if ra.isdigit():
                wait = min(60.0, max(0.0, float(ra)))
            _sleep_check(wait, stop_flag)
        except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError) as e:
            last_err = str(getattr(e, "reason", None) or e)[:300]
            if not retry_network or attempt == RETRY_ATTEMPTS - 1:
                raise RuntimeError(f"语音识别接口连接失败：{last_err}") from e
            wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
            _sleep_check(wait, stop_flag)
        except ValueError as e:
            raise RuntimeError(f"语音识别接口返回了无效 JSON：{e}") from e
    raise RuntimeError(f"语音识别接口请求失败：{last_err}")


# ---------------------------------------------------------------- 后端一：Qwen3-ASR 识别服务

class _ServerJobFailed(RuntimeError):
    """服务端识别任务本身返回 failed，区别于网络/鉴权/超时异常。"""


def _server_submit_and_poll(
    cfg: ASRConfig,
    wav_path: str,
    *,
    terms: list[str],
    language: Optional[str],
    timeout: float,
    stop_flag: StopFlag,
) -> dict:
    with open(wav_path, "rb") as f:
        wav_bytes = f.read()
    fields = [("timestamps", "true")]
    if terms:
        fields.append(("context", " ".join(terms)))
    if language:
        fields.append(("language", language))
    body, content_type = _encode_multipart(fields, [("audio", os.path.basename(wav_path), "audio/wav", wav_bytes)])
    headers = {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": content_type, "Accept": "application/json"}
    submitted = _http_json(
        f"{cfg.api_base}/transcribe", method="POST", headers=headers, body=body,
        timeout=min(timeout, SUBMIT_TIMEOUT), stop_flag=stop_flag,
        retry_statuses=SUBMIT_RETRY_STATUSES, retry_network=False,
    )
    job_id = str(submitted.get("job_id") or "").strip()
    if not job_id:
        raise RuntimeError(f"识别服务没有返回 job_id：{submitted}")

    poll_headers = {"Authorization": f"Bearer {cfg.api_key}", "Accept": "application/json"}
    deadline = time.monotonic() + max(60.0, timeout)
    while True:
        if stop_flag and stop_flag():
            raise Stopped("用户停止了任务")
        if time.monotonic() > deadline:
            raise RuntimeError(f"语音识别超时（超过 {int(timeout // 60)} 分钟）")
        status_resp = _http_json(
            f"{cfg.api_base}/jobs/{quote(str(job_id), safe='')}", method="GET", headers=poll_headers,
            timeout=30.0, stop_flag=stop_flag,
        )
        st = str(status_resp.get("status") or "").lower()
        if st == "completed":
            res = status_resp.get("result")
            return res if isinstance(res, dict) else {}
        if st == "failed":
            raise _ServerJobFailed(f"语音识别失败：{status_resp.get('error') or '服务端返回失败'}")
        _sleep_check(POLL_SECONDS, stop_flag)


MODEL_NAME_MAX_CHARS = 80


def clean_model_name(raw: object) -> str:
    """服务报来的模型名要写进转写稿开头的「字幕来源」那一行，先洗一遍：
    控制字符（含换行）换成空格、连续空白并成一个，成一行；去掉「，」「）」（那一行按它们切开，见 pipeline._ASR_NOTE_RE）；
    以 / 或 ~ 开头的（模型目录的路径）只留最后一段；最长 MODEL_NAME_MAX_CHARS 个字。"""
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in str(raw if raw is not None else ""))
    text = re.sub(r"\s+", " ", text.replace("，", "").replace("）", "")).strip()
    if text.startswith(("/", "~")):
        text = text.rstrip("/").rsplit("/", 1)[-1].strip()
    return text[:MODEL_NAME_MAX_CHARS].strip()


def _server_model(cfg: ASRConfig) -> str:
    """尽力读 GET /health 里的 model（服务启动参数决定），洗过再用（clean_model_name）；
    任何失败返回空串，不重试、不影响识别。"""
    req = urllib.request.Request(f"{cfg.api_base}/health", method="GET",
                                 headers={"Authorization": f"Bearer {cfg.api_key}", "Accept": "application/json",
                                          "User-Agent": SPARK_UA})
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return clean_model_name(data.get("model")) if isinstance(data, dict) else ""
    except Exception:  # noqa: BLE001
        return ""


def transcribe_asr_server(
    cfg: ASRConfig,
    wav_path: str,
    *,
    terms: list[str],
    title_is_chinese: bool,
    duration: float,
    stop_flag: StopFlag = None,
) -> tuple[list[tuple[str, str]], str, str, str, bool]:
    """返回 (cues, language, full_text, model_tag, needs_punctuate)。"""
    _enforce_upload_policy(cfg)
    timeout = 1800.0 + float(duration or 3600.0)
    try:
        result = _server_submit_and_poll(cfg, wav_path, terms=terms, language=None, timeout=timeout, stop_flag=stop_flag)
    except Stopped:
        raise
    except _ServerJobFailed:
        if not title_is_chinese:
            raise
        result = _server_submit_and_poll(
            cfg, wav_path, terms=terms, language="Chinese", timeout=timeout, stop_flag=stop_flag
        )

    language = str(result.get("language") or "").strip()
    full_text = str(result.get("text") or "").strip()
    segments = result.get("segments") or []
    chunks = result.get("chunks") or []
    if segments:
        cues = group_word_segments(segments)
        needs_punct = True
    elif chunks:
        cues = [(f"{fmt_vtt_ts(s)} --> {fmt_vtt_ts(e)}", t) for s, e, t in _cues_from_segments(chunks)]
        needs_punct = False
    elif full_text:
        cues = [(f"00:00:00.000 --> {fmt_vtt_ts(max(1.0, duration or 1.0))}", full_text)]
        needs_punct = False
    else:
        cues = []
        needs_punct = False

    model_tag = f"asr_server:{_server_model(cfg) or 'server-default'}"
    return cues, language, full_text, model_tag, needs_punct


# ---------------------------------------------------------------- 后端二：通用 /v1/audio/transcriptions

def _transcriptions_url(base: str) -> str:
    clean = base.rstrip("/")
    if clean.endswith("/audio/transcriptions"):
        return clean
    if clean.endswith("/v1"):
        return clean + "/audio/transcriptions"
    return clean + "/v1/audio/transcriptions"


def wav_duration_seconds(wav_path: str) -> float:
    try:
        with wave.open(wav_path, "rb") as w:
            rate = w.getframerate() or 16000
            return w.getnframes() / float(rate)
    except (OSError, wave.Error):
        return 0.0


def detect_silences(wav_path: str, ffmpeg: str, stop_flag: StopFlag = None) -> list[float]:
    """用 ffmpeg silencedetect 找停顿中点（秒），失败时返回空列表。"""
    if not ffmpeg:
        return []
    cmd = [ffmpeg, "-i", wav_path, "-af", "silencedetect=noise=-30dB:d=0.5", "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if stop_flag and stop_flag():
        raise Stopped("用户停止了任务")
    out = proc.stdout or ""
    starts = [float(m.group(1)) for m in _SILENCE_START_RE.finditer(out)]
    ends = [float(m.group(1)) for m in _SILENCE_END_RE.finditer(out)]
    return [(s + e) / 2.0 for s, e in zip(starts, ends) if e >= s]


def compute_chunk_ranges(
    total_duration: float,
    silences: list[float],
    *,
    max_seconds: float = MAX_CHUNK_SECONDS,
    overlap: float = CHUNK_OVERLAP_SECONDS,
) -> list[tuple[float, float]]:
    """把 [0, total_duration] 按停顿点切分成 [(start, end), ...]，每块长度 <= max_seconds。"""
    if total_duration <= 0:
        return [(0.0, 0.0)]
    if total_duration <= max_seconds:
        return [(0.0, total_duration)]
    ranges: list[tuple[float, float]] = []
    cur = 0.0
    sorted_silences = sorted(silences)
    while cur < total_duration - 0.1:
        limit = min(total_duration, cur + max_seconds)
        if limit >= total_duration - 0.1:
            ranges.append((cur, total_duration))
            break
        window_low = cur + max_seconds * 0.5
        candidates = [t for t in sorted_silences if window_low <= t <= limit]
        if candidates:
            cut = candidates[-1]
            ranges.append((cur, cut))
            cur = max(0.0, cut - overlap)
        else:
            ranges.append((cur, limit))
            cur = max(0.0, limit - overlap)
        if len(ranges) > 2000:  # 防极端参数死循环
            break
    return ranges


def _split_wav_chunk(ffmpeg: str, wav_path: str, out_path: str, start: float, duration: float) -> None:
    cmd = [
        ffmpeg, "-loglevel", "error", "-y",
        "-ss", f"{start:.3f}", "-t", f"{max(0.1, duration):.3f}",
        "-i", wav_path, "-c", "copy", out_path,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False)
    if proc.returncode != 0 or not os.path.isfile(out_path):
        raise RuntimeError(f"切分音频块失败：{(proc.stdout or '').strip()[-200:]}")


def _chunk_cache_fingerprint(cfg: ASRConfig, ranges: list[tuple[float, float]]) -> str:
    payload = json.dumps({
        "backend": cfg.backend, "api_base": cfg.api_base, "model": cfg.model,
        "ranges": [[round(s, 2), round(e, 2)] for s, e in ranges],
    }, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _merge_chunk_segments(all_chunks: list[list[tuple[float, float, str]]]) -> list[tuple[str, str]]:
    """合并多个块的绝对时间段，去掉块间重叠窗口里的重复段。"""
    merged: list[tuple[float, float, str]] = []
    for chunk_segs in all_chunks:
        prev_end = merged[-1][1] if merged else -1.0
        for s, e, text in chunk_segs:
            if prev_end >= 0 and s < prev_end - 0.3 and e <= prev_end + 0.5:
                continue
            merged.append((s, e, text))
    return [(f"{fmt_vtt_ts(s)} --> {fmt_vtt_ts(max(e, s))}", text) for s, e, text in merged]


def transcribe_openai_audio(
    cfg: ASRConfig,
    wav_path: str,
    *,
    video_id: str,
    cache_dir: str,
    tmp_dir: str,
    ffmpeg: str,
    terms: list[str],
    duration: float,
    stop_flag: StopFlag = None,
    max_chunk_bytes: int = MAX_CHUNK_BYTES,
    max_chunk_seconds: float = MAX_CHUNK_SECONDS,
) -> tuple[list[tuple[str, str]], str, str, str, bool]:
    """走通用 `/v1/audio/transcriptions`，支持长音频分块、块级缓存、退避重试与随时停止。"""
    _enforce_upload_policy(cfg)
    url = _transcriptions_url(cfg.api_base)
    wav_dur = wav_duration_seconds(wav_path) or float(duration or 0.0)
    wav_size = os.path.getsize(wav_path) if os.path.isfile(wav_path) else 0

    need_split = (wav_size > max_chunk_bytes > 0) or (wav_dur > max_chunk_seconds > 0)
    if need_split and wav_dur > 0:
        effective_max_seconds = max_chunk_seconds if max_chunk_seconds > 0 else wav_dur
        if wav_size > max_chunk_bytes > 0:
            bytes_per_sec = wav_size / wav_dur
            if bytes_per_sec > 0:
                effective_max_seconds = min(
                    effective_max_seconds,
                    max(CHUNK_OVERLAP_SECONDS + 1.0, (max_chunk_bytes / bytes_per_sec) * 0.95),
                )
        effective_max_seconds = max(effective_max_seconds, CHUNK_OVERLAP_SECONDS + 1.0)
        silences = detect_silences(wav_path, ffmpeg, stop_flag=stop_flag)
        ranges = compute_chunk_ranges(wav_dur, silences, max_seconds=effective_max_seconds)
    else:
        ranges = [(0.0, wav_dur)]

    chunk_cache_dir = os.path.join(cache_dir, f"{video_id}.asr.chunks")
    os.makedirs(chunk_cache_dir, exist_ok=True)
    fp = _chunk_cache_fingerprint(cfg, ranges)
    meta_file = os.path.join(chunk_cache_dir, "meta.json")
    try:
        with open(meta_file, encoding="utf-8") as f:
            meta_obj = json.load(f)
            old_fp = meta_obj.get("fingerprint") if isinstance(meta_obj, dict) else None
    except (OSError, ValueError):
        old_fp = None
    if old_fp != fp:
        shutil.rmtree(chunk_cache_dir, ignore_errors=True)
        os.makedirs(chunk_cache_dir, exist_ok=True)
        atomic.write_json(meta_file, {"fingerprint": fp, "chunks": len(ranges)})

    prompt_str = " ".join(terms)[:600] if terms else ""
    all_chunk_segs: list[list[tuple[float, float, str]]] = []
    detected_lang = ""
    full_texts: list[str] = []

    for idx, (start, end) in enumerate(ranges):
        if stop_flag and stop_flag():
            raise Stopped("用户停止了任务")
        cached_chunk = os.path.join(chunk_cache_dir, f"chunk_{idx:04d}.json")
        if os.path.isfile(cached_chunk):
            try:
                with open(cached_chunk, encoding="utf-8") as f:
                    loaded = json.load(f)
                    resp = loaded if isinstance(loaded, dict) else None
            except (OSError, ValueError):
                resp = None
        else:
            resp = None

        if resp is None:
            if len(ranges) == 1:
                piece_path = wav_path
            else:
                piece_path = os.path.join(tmp_dir, f"chunk_{idx:04d}.wav")
                _split_wav_chunk(ffmpeg, wav_path, piece_path, start, end - start)
            with open(piece_path, "rb") as f:
                piece_bytes = f.read()
            fields = [
                ("model", cfg.model),
                ("response_format", "verbose_json"),
                ("timestamp_granularities[]", "segment"),
            ]
            if prompt_str:
                fields.append(("prompt", prompt_str))
            body, content_type = _encode_multipart(
                fields, [("file", f"chunk_{idx:04d}.wav", "audio/wav", piece_bytes)]
            )
            headers = {
                "Authorization": f"Bearer {cfg.api_key}",
                "Content-Type": content_type,
                "Accept": "application/json",
            }
            resp = _http_json(
                url, method="POST", headers=headers, body=body,
                timeout=HTTP_CHUNK_TIMEOUT, stop_flag=stop_flag,
            )
            atomic.write_json(cached_chunk, resp)

        if not detected_lang and resp.get("language"):
            detected_lang = str(resp.get("language") or "").strip()
        chunk_text = str(resp.get("text") or "").strip()
        if chunk_text:
            full_texts.append(chunk_text)
        segs = resp.get("segments") or []
        if segs:
            all_chunk_segs.append(_cues_from_segments(segs, offset=start))
        elif chunk_text:
            all_chunk_segs.append([(start, max(end, start + 1.0), chunk_text)])
        else:
            all_chunk_segs.append([])

    # 全部块完成后清理块级缓存目录
    shutil.rmtree(chunk_cache_dir, ignore_errors=True)
    cues = _merge_chunk_segments(all_chunk_segs)
    model_tag = f"openai_audio:{cfg.model}"
    return cues, detected_lang, " ".join(full_texts), model_tag, False
