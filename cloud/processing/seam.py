"""云端跟个人版处理代码的接缝（云端第 1 步方案 2.1、8.1、8.2 节）。cloud/ 里只有这个文件能导入 apps。

做三件事，都只用调用方显式给的位置和配置，不读个人版的设置、钥匙、$SPARK_HOME、笔记库：
- discover(url)：探一个链接，取名字和来源类型（加订阅时用）。
- check(lib, sub)：检查一个公共订阅有没有新内容（tracking.check，订阅列表和锁目录都显式传）。
- process(lib, sub, policy, max_items)：处理新内容，最多 max_items 条（发表时间最近的先做）。
  - 信息（track）：tracking.run_batch，make_brief=False（不出本批简报，方案 8.2 节）。
  - 播客（podcast）：pipeline.process_job，参数跟个人版「更新」一个播客订阅时一样（core/services/subscription_run
    .update_podcast 加 meeting_run 补的默认值），只是 out_dir 直接给订阅的文件夹。

几条固定的做法：
- YouTube 不用任何登录 cookie：一律传 pipeline.NO_COOKIES。被拦的条目算「等补取」，不算失败、不重试。
- 模型只走 OpenRouter 官方地址（policy.verify 交出去之前再核一遍）；core/llm_gate.gate_key 遇到它直接返回 None，
  不读设置。转写配置一律显式传一份 ASRConfig：没开转写时传一份空的（backend 为空），处理代码就不会去读设置。
  开了转写时没字幕的当场识别（allow_asr），没开时留在「等转写」。
- 处理记录的锁都在公共库的锁目录里：信息订阅由 tracking 一路往下传 manifest_locks_dir；播客订阅在整个
  process_job 期间先拿着这个文件夹的锁（core/manifest.manifest_lock 的 locks_dir），process_job 里面不带锁目录的
  读改写都嵌套在它里面，沿用这把锁，不会去找默认锁目录（设置文件旁边的 locks/）。
- 错误文字交出去之前去掉钥匙（_scrub）。
- 新文件名按 UTF-8 不超过 NAME_MAX_BYTES 字节（ext4 一个名字最多 255 字节）：run_batch、process_job 都传 max_name_bytes。
- UA 沿用个人版现状（方案 11.4 节，用户定）。
"""

from __future__ import annotations

import os
from typing import Callable, Optional

from apps.summit import asr_backends, pipeline, tracking
from core import manifest as core_manifest
from core import subscriptions_store as store

from cloud.processing import policy as _policy
from cloud.public import subscriptions as public_subs
from cloud.public.library import NAME_MAX_BYTES, PublicLibrary

COOKIES = pipeline.NO_COOKIES
SUMMARY_LENGTH = "medium"          # 同个人版设置的默认（ai.summary_length）
LANG_PREFS = ["en"]                # 同个人版设置的默认（ai.lang_prefs）
SPEECH_LANG_MODE = "bilingual"     # 同个人版的默认（meeting_run）
MAX_CHARS = pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS
# 播客的一条被 YouTube 拦了时，process_job 记在这一行上的错误（pipeline.subtitle_error_message）
_BLOCKED_ROW_ERRORS = tuple(pipeline.subtitle_error_message(r) for r in tracking.YOUTUBE_BLOCKED_REASONS)

ProgressCB = Callable[[str], None]


# ---------------------------------------------------------------- 配置

def asr_config(settings: _policy.ASRSettings) -> asr_backends.ASRConfig:
    """policy 的转写配置换成 apps 里的 ASRConfig。没开转写时也给一份（backend 为空）：处理代码拿到它就不读设置。"""
    if not settings.enabled:
        return asr_backends.ASRConfig(backend="", api_base="", model="", api_key="", allow_cloud_upload=False)
    return asr_backends.ASRConfig(backend=settings.backend, api_base=settings.api_base, model=settings.model,
                                  api_key=settings.api_key, allow_cloud_upload=True)


def _secrets(policy: Optional[_policy.Policy]) -> list[str]:
    if policy is None:
        return []
    return [s for s in (policy.model.api_key, policy.asr.api_key) if s]


def _scrub(text: object, secrets: list[str]) -> str:
    out = str(text or "")
    for s in secrets:
        out = out.replace(s, "***")
    return out


# ---------------------------------------------------------------- 探测、检查

def discover(url: str) -> dict:
    """探一个链接：{name, source_type, count}。只发列表请求，不碰模型；YouTube 不带 cookie。"""
    got = pipeline.fetch_playlist(url, light=True, cookies=COOKIES)
    entries = got.get("entries") or []
    source_type = entries[0].get("source_type") if entries and entries[0].get("source_type") else ""
    if not source_type:
        try:
            source_type = "youtube" if pipeline.parse_youtube_url(url) else "unknown"
        except pipeline.NotYouTubeLink:
            source_type = "unknown"
    return {"name": got.get("summit_title") or "", "source_type": source_type, "count": len(entries)}


def check(lib: PublicLibrary, sub: dict) -> dict:
    """tracking.check：订阅列表、处理记录的锁都在公共库里；YouTube 不带 cookie。总是重新抓列表（fresh）。"""
    return tracking.check(sub, fresh=True, subscriptions=public_subs.location(lib),
                          manifest_locks_dir=lib.locks_dir, cookies=COOKIES)


def _ok_ids(folder: str) -> set[str]:
    try:
        rows = core_manifest.load(folder)["entries"]
    except (core_manifest.ManifestCorrupt, OSError):
        return set()
    return {k for k, r in rows.items() if isinstance(r, dict) and r.get("ok")}


def _newest(entries: list[dict], limit: int) -> list[dict]:
    """选 limit 条：从没试过的先做，上次没成功的（等补取、模型出错，带 last_error）排在后面；
    同一类里发表时间最近的先做（find_new 已经按日期从新到旧排好，sorted 是稳定的）。
    这样一直失败的几条不会每轮都占满名额，把更早的新内容挤掉。"""
    ordered = sorted(entries, key=lambda e: bool(e.get("last_error")))
    return list(ordered[:max(0, limit)])


# ---------------------------------------------------------------- 处理

def process(lib: PublicLibrary, sub: dict, policy: _policy.Policy, *, max_items: int,
            stop_flag: Optional[Callable[[], bool]] = None, progress: Optional[ProgressCB] = None) -> dict:
    """处理一个公共订阅的新内容，最多 max_items 条。返回
    {found, selected, processed, failed, waiting, pending_fetch, stopped, errors}。
    processed 按处理记录前后对比算：这次选中的条目里，处理前不是 ok、处理后是 ok 的条数。"""
    _policy.verify(policy)   # 后端、地址、钥匙不合规的，在发任何请求之前拒掉
    if max_items < 1:
        raise ValueError("每次最多处理的条数要大于 0")
    sub = store.get(sub["id"], location=public_subs.location(lib)) or sub   # 用列表里最新的那份
    folder = sub["folder"]
    secrets = _secrets(policy)

    def report(kw: dict) -> None:
        if progress and kw.get("log"):
            progress(_scrub(kw["log"], secrets))

    cfg = asr_config(policy.asr)
    if sub.get("kind") == "podcast":
        entries = tracking.podcast_entries(sub, cookies=COOKIES).get("entries") or []
        new = tracking.find_new(sub, entries, only_newer=True)
    else:
        entries = tracking.list_entries(sub, cookies=COOKIES).get("entries") or []
        new = tracking.find_new(sub, entries)
    chosen = _newest(new, max_items)
    out = {"found": len(new), "selected": len(chosen), "processed": 0, "failed": 0, "waiting": 0,
           "pending_fetch": 0, "stopped": False, "errors": []}
    if not chosen:
        return out
    ids = [e["id"] for e in chosen]
    before = _ok_ids(folder)

    if sub.get("kind") == "podcast":
        result = _process_podcast(lib, sub, entries, chosen, policy, cfg, stop_flag, report)
        rows = result.get("rows") or []
        failed_rows = [r for r in rows if not r.get("ok") and not core_manifest.awaiting_transcription(r)]
        blocked = [r for r in failed_rows if str(r.get("error") or "") in _BLOCKED_ROW_ERRORS]
        out["pending_fetch"] = len(blocked)
        out["failed"] = len(failed_rows) - len(blocked)
        out["waiting"] = len(result.get("waiting_entries") or [])
        out["stopped"] = bool(result.get("stopped"))
        out["errors"] = [_scrub(r.get("error"), secrets) for r in failed_rows if r not in blocked][:20]
    else:
        result = tracking.run_batch(
            [(sub, ids)], output_dir=lib.spark_dir, llm=policy.model.llm(), summary_length=SUMMARY_LENGTH,
            max_chars=MAX_CHARS, make_brief=False, stop_flag=stop_flag, progress_cb=report,
            allow_asr=policy.asr.enabled, asr_config=cfg, cookies=COOKIES, manifest_locks_dir=lib.locks_dir,
            max_name_bytes=NAME_MAX_BYTES)
        out["failed"] = sum(int(f.get("count") or 1) for f in result.get("failed") or [])
        out["waiting"] = len(result.get("waiting") or [])
        out["pending_fetch"] = len(result.get("pending_fetch") or [])
        out["stopped"] = bool(result.get("stopped"))
        out["errors"] = [_scrub(f.get("error"), secrets) for f in result.get("failed") or []][:20]
    after = _ok_ids(folder)
    out["processed"] = len({i for i in ids if i in after and i not in before})
    return out


def _process_podcast(lib: PublicLibrary, sub: dict, entries: list[dict], chosen: list[dict],
                     policy: _policy.Policy, cfg: asr_backends.ASRConfig,
                     stop_flag: Optional[Callable[[], bool]], report) -> dict:
    """跟个人版「更新」播客订阅同一套参数调 process_job（core/services/subscription_run.update_podcast、meeting_run）。"""
    folder = sub["folder"]
    order = {e.get("id"): i for i, e in enumerate(entries)}
    picked = sorted((dict(e) for e in chosen), key=lambda e: order.get(e.get("id"), 0))   # 按源里原来的先后
    for e in picked:
        e.pop("last_error", None)
        if store.is_dialogue(sub):
            e["session_type_override"] = e.get("session_type_override") or "discussion"
    try:
        host = core_manifest.load(folder).get("host_name") or ""
    except (core_manifest.ManifestCorrupt, OSError):
        host = ""
    m = policy.model
    with core_manifest.manifest_lock(folder, locks_dir=lib.locks_dir):
        return pipeline.process_job(
            summit_title=os.path.basename(folder), source_url=sub["url"], entries=picked,
            output_base_dir=os.path.dirname(folder), out_dir=folder,
            backend=m.backend, api_key=m.api_key, model=m.model, api_base=m.api_base,
            overall_model=m.overall_model, max_transcript_chars=MAX_CHARS, lang_prefs=list(LANG_PREFS),
            do_summary=True, do_overall_summary=True, regenerate_summary=True,
            do_speaker_label=True, do_speech_script=True, speech_lang_mode=SPEECH_LANG_MODE,
            skip_existing=True, content_type="series", summary_length=SUMMARY_LENGTH,
            index_title=sub.get("name") or None, host_name=sub.get("host_name") or host,
            topic_plan=None,   # 公共订阅没有输出计划
            stop_flag=stop_flag, progress_cb=report,
            allow_asr=policy.asr.enabled, asr_config=cfg, cookies=COOKIES, max_name_bytes=NAME_MAX_BYTES,
        )
