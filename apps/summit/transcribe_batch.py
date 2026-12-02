"""转写批次（docs/电脑端演进方案.md 决定 12）：对「等转写」的条目再跑一次同样的处理，这次允许识别。

- 队列就是处理记录里「等转写」的行（core/manifest.WAIT_KEY），不另存一份；服务重启后扫一遍就能重建。
- 会议、节目文件夹：按行上记的设置分组，每组调一次 pipeline.process_job(allow_asr=True, out_dir=那个文件夹)，
  跑完照常刷新总结、单集小结、索引页。主持人、内容类型、分组取处理记录顶层的。
  分组大会的专题文件夹（带 collection）同 recording_batch：文件夹里不写总结，跑完调 recording_summaries.generate
  重写这个专题的大专题总结和大会总结。
- 信息跟进的文件夹：逐条调 tracking.process_item(allow_asr=True)。简报不重出。
- 模型和钥匙用开始时的当前设置（调用方传 llm）。整批占着 Ollama 闸门（core/llm_gate.hold_for），等的时候能停。
- 识别结果在缓存里（local_asr：{id}.asr.vtt 加 {id}.asr.json）。整理中断后重跑不再识别。

这个模块不碰网络服务的状态；登记任务、占文件夹由 server.py 做（reserve）。
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import Callable, ContextManager, Iterable, Optional

from core import layout
from core import llm_gate
from core import manifest as core_manifest

from . import local_asr
from . import pipeline
from . import recording_groups
from core import subscriptions_store as store
from . import tracking

ProgressCB = Callable[[dict], None]


class FolderBusy(Exception):
    """reserve 占不到这个文件夹（别的任务正在写它）。"""


# ---------------------------------------------------------------- 扫描

def _ignored_by_folder() -> dict[str, set]:
    """订阅里忽略掉的条目（ignored_ids），按文件夹分：find_new、waiting_entries 不列它们，转写批次也不跑。"""
    out: dict[str, set] = {}
    try:
        subs = store.list_all()
    except Exception:  # noqa: BLE001  订阅表读不出来：当没有忽略的
        return out
    for sub in subs:
        if sub.get("folder") and sub.get("ignored_ids"):
            out.setdefault(core_manifest.lock_key(sub["folder"]), set()).update(str(i) for i in sub["ignored_ids"])
    return out


def scan(roots: Iterable[str]) -> list[dict]:
    """在这些输出根目录下找「等转写」的行。返回 [{folder, kind, rows: {条目 id: 行}}]，kind 是 track / summit / series。
    同一个文件夹只算一次；处理记录读不出来的跳过；订阅里忽略掉的条目不算（同 tracking.waiting_entries）。"""
    seen: set[str] = set()
    ignored = _ignored_by_folder()
    out: list[dict] = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for path in sorted(recording_groups.manifest_paths(root)):
            folder = os.path.realpath(str(path.parent))
            key = core_manifest.lock_key(folder)
            if key in seen:
                continue
            seen.add(key)
            try:
                manifest = core_manifest.load(folder)
            except core_manifest.ManifestCorrupt:
                continue
            skip = ignored.get(key, set())
            rows = {eid: row for eid, row in manifest["entries"].items()
                    if core_manifest.awaiting_transcription(row) and eid not in skip}
            if not rows:
                continue
            if layout.is_track_dir(Path(folder).parent.name):   # 信息/ 或老布局的 信息跟进/ 下的订阅
                kind = "track"
            else:
                kind = "series" if manifest.get("content_type") == "series" else "summit"
            out.append({"folder": folder, "kind": kind, "rows": rows})
    # 分组大会：大会目录的处理记录汇总了各专题文件夹的行（recording_organizer 拷过去的）。
    # 同一条在下面的专题文件夹里也有，就只算专题文件夹那一份，大会目录不跑
    for item in out:
        below = [o for o in out if o is not item and o["folder"].startswith(item["folder"] + os.sep)]
        for eid in [e for e in item["rows"] if any(e in o["rows"] for o in below)]:
            del item["rows"][eid]
    return [item for item in out if item["rows"]]


def _seconds(row: dict) -> int:
    try:
        return max(0, int(float(((row.get("entry") or {}).get("duration")) or 0)))
    except (TypeError, ValueError):
        return 0


def describe(items: list[dict]) -> dict:
    """{count, seconds, unknown, text}：text 是「N 条等转写，共 X 小时」；有时长不知道的，加「其中 k 条时长未知」。
    时长取行里 entry.duration（秒）；0 或没有算不知道。"""
    rows = [row for item in items for row in item["rows"].values()]
    seconds = sum(_seconds(r) for r in rows)
    unknown = sum(1 for r in rows if not _seconds(r))
    if not rows:
        text = "没有等转写的条目"
    else:
        text = f"{len(rows)} 条等转写，共 {seconds / 3600:.1f} 小时"
        if unknown:
            text += f"（其中 {unknown} 条时长未知）"
    return {"count": len(rows), "seconds": seconds, "unknown": unknown, "text": text}


# ---------------------------------------------------------------- 跑

def _settings(row: dict) -> dict:
    st = row.get(core_manifest.WAIT_KEY) or {}
    return {k: st.get(k) for k in core_manifest.WAIT_SETTING_KEYS}


def _group_key(st: dict) -> tuple:
    return (bool(st.get("do_speech_script")), st.get("speech_lang_mode") or "bilingual",
            st.get("summary_length") or "medium", tuple(st.get("lang_prefs") or ()), bool(st.get("do_speaker_label")))


PAUSE_POLL_SECONDS = 0.5


def _wait_if_paused(pause_flag, stop_flag, report) -> None:
    """暂停了就在这里等到续跑或停止（条目之间、文件夹之间）。等的时候让出 Ollama 闸门，同信息跟进、会议任务。"""
    def stopped() -> bool:
        return bool(stop_flag and stop_flag())

    if not (pause_flag and pause_flag()) or stopped():
        return
    with llm_gate.released(stop_flag=stop_flag,
                           on_wait=lambda: report({"log": f"⏳ {llm_gate.WAIT_MESSAGE}", "stage": "paused"})):
        # 先让出闸门再报「已暂停」：别人看到 paused 时闸门已经空出来了
        report({"log": "⏸️ 已暂停，等待继续……", "stage": "paused"})
        while pause_flag() and not stopped():
            time.sleep(PAUSE_POLL_SECONDS)
    if not stopped():
        report({"log": "▶️ 已继续", "stage": "running"})


def _run_pipeline_folder(item: dict, *, llm: dict, max_chars: int, overall_model: str,
                         stop_flag, report, pause_flag=None, given: Optional[dict] = None) -> dict:
    """会议、节目文件夹：按设置分组跑 process_job。返回 {ok, waiting, failed, no_content, stopped}。"""
    folder = item["folder"]
    manifest = core_manifest.load(folder)
    groups: dict[tuple, list[dict]] = {}
    for eid, row in item["rows"].items():
        st = _settings(row)
        entry = dict(row.get("entry") or {}, id=eid)
        entry["title"] = entry.get("title") or eid
        entry["want_summary"] = st.get("do_summary") is not False
        groups.setdefault(_group_key(st), []).append(entry)
    title = pipeline._read_summit_title_from_readme(folder)
    # 分组大会的专题文件夹（带 collection）：同 recording_batch，文件夹里不写总结；大专题总结和大会总结跑完后另外刷新
    grouped = bool(manifest.get("collection"))
    counts = {"ok": 0, "waiting": 0, "failed": 0, "no_content": 0, "stopped": False}
    for (do_speech, lang_mode, length, lang_prefs, do_speakers), entries in groups.items():
        _wait_if_paused(pause_flag, stop_flag, report)
        if stop_flag and stop_flag():
            counts["stopped"] = True
            break
        result = pipeline.process_job(
            summit_title=title, index_title=title, source_url=manifest.get("source_url") or "",
            entries=entries, output_base_dir=os.path.dirname(folder), out_dir=folder,
            collection=manifest.get("collection"),
            backend=llm["backend"], api_key=llm.get("api_key", ""), model=llm.get("model", ""),
            api_base=llm.get("api_base", ""), overall_model=overall_model, max_transcript_chars=max_chars,
            lang_prefs=list(lang_prefs) or ["en"], do_summary=True,
            do_overall_summary=False if grouped else any(e["want_summary"] for e in entries), regenerate_summary=True,
            do_speaker_label=do_speakers, do_speech_script=do_speech, speech_lang_mode=lang_mode,
            summary_length=length, content_type=item["kind"], host_name=manifest.get("host_name") or "",
            allow_asr=True, stop_flag=stop_flag, pause_flag=pause_flag, progress_cb=report, **(given or {}))
        for row in result.get("rows") or []:
            if row.get("ok"):
                counts["ok"] += 1
            elif core_manifest.awaiting_transcription(row):
                counts["waiting"] += 1
            elif row.get("no_content"):
                counts["no_content"] += 1
            else:
                counts["failed"] += 1
        if result.get("stopped"):
            counts["stopped"] = True
            break
    if grouped and counts["ok"] and not counts["stopped"] and not (stop_flag and stop_flag()):
        snapshot = pipeline._grouped_conference(folder, core_manifest.load(folder))
        if snapshot is not None:
            _refresh_conference_summaries(folder, snapshot, llm=llm, overall_model=overall_model,
                                          stop_flag=stop_flag, report=report)
    return counts


def _refresh_conference_summaries(folder: str, snapshot: dict, *, llm: dict, overall_model: str,
                                  stop_flag, report) -> None:
    """分组大会的一个专题跑完：重写这个专题的大专题总结，再重写大会总结（同 recording_batch，
    recording_summaries.generate 传 track_ids）。出错只记一行，转写好的议题不受影响。"""
    from . import recording_guide, recording_summaries
    data = recording_guide.recorded_content.normalize_directory(snapshot)
    name = os.path.basename(folder)
    topic = next((g for g in recording_groups.groups(data.get("recorded_tracks") or []) if g.get("folder") == name), None)
    if topic is None:
        report({"log": f"  ⚠️ 没找到专题 {name} 的分类记录，大专题总结和大会总结没更新，可在大会导航里重试"})
        return
    config = {k: llm.get(k, "") for k in ("backend", "api_key", "api_base")}
    config["model"] = overall_model or llm.get("model", "")
    track_ids = [] if topic.get("summary_role") == "overview" else [topic["id"]]
    report({"log": f"  正在更新大专题总结和大会总结：{topic.get('title') or name}…", "stage": "summarizing"})
    try:
        recording_summaries.generate(data=snapshot, output_dir=os.path.dirname(os.path.dirname(folder)),
                                     track_ids=track_ids, config=config, stop_flag=stop_flag)
    except pipeline.Stopped:
        raise
    except Exception as e:  # noqa: BLE001
        report({"log": f"  ⚠️ 大专题总结或大会总结没更新：{e}；议题已保存，可在大会导航里重试"})


def _track_sub(folder: str) -> dict:
    """信息跟进文件夹对应的订阅；找不到（订阅删了、改过文件夹）就用文件夹名凑一个。"""
    key = core_manifest.lock_key(folder)
    try:
        for sub in store.list_all("track"):
            if sub.get("folder") and core_manifest.lock_key(sub["folder"]) == key:
                return sub
    except Exception:  # noqa: BLE001  订阅表读不出来：不影响转写
        pass
    return {"folder": folder, "name": os.path.basename(folder), "kind": "track"}


def _run_track_folder(item: dict, *, llm: dict, max_chars: int, stop_flag, report, pause_flag=None) -> dict:
    sub = _track_sub(item["folder"])
    counts = {"ok": 0, "waiting": 0, "failed": 0, "no_content": 0, "stopped": False}
    for eid, row in item["rows"].items():
        _wait_if_paused(pause_flag, stop_flag, report)   # 条目之间：上一条已经存好
        if stop_flag and stop_flag():
            counts["stopped"] = True
            break
        # 扫描以后这一行可能变了（别的任务做成了、手机交来了）：现在还在等转写才跑，按现在的行跑
        row = core_manifest.load(item["folder"])["entries"].get(eid)
        if not core_manifest.awaiting_transcription(row):
            report({"log": f"  这一条已经不在等转写了，跳过：{eid}"})
            continue
        entry = dict(row.get("entry") or {}, id=eid)
        report({"log": f"  {sub.get('name') or ''}：{entry.get('title') or eid}"})
        res = tracking.process_item(sub, entry, llm=llm, summary_length=_settings(row).get("summary_length") or "medium",
                                    max_chars=max_chars, stop_flag=stop_flag, allow_asr=True)
        if res.get("ok"):
            counts["ok"] += 1
        elif res.get("waiting"):
            counts["waiting"] += 1
            report({"log": f"  ⏳ {res.get('error')}"})
        else:
            after = core_manifest.load(item["folder"])["entries"].get(eid) or {}
            counts["no_content" if after.get("no_content") else "failed"] += 1
            report({"log": f"  ⚠️ {res.get('error')}"})
    return counts


def run(items: list[dict], *, llm: dict, max_chars: int = pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS,
        overall_model: str = "", stop_flag: Optional[Callable[[], bool]] = None,
        progress_cb: Optional[ProgressCB] = None,
        reserve: Optional[Callable[[str], ContextManager]] = None,
        pause_flag: Optional[Callable[[], bool]] = None,
        asr_config=None, cookies=None) -> dict:
    """跑一批。items 是 scan 的结果。reserve(文件夹) 返回一个上下文：跑这个文件夹期间占着它，占不到抛 FolderBusy
    （这个文件夹这次跳过，等转写的行留着）。pause_flag() 为真时在条目之间、文件夹之间停下等，不打断正在做的那一条，
    等的时候让出 Ollama 闸门；停止能打断等待。返回 {ok, waiting, failed, no_content, skipped, stopped}；
    语音识别没配好时整批不开始，另带 asr_unavailable（原因）。
    asr_config（asr_backends.ASRConfig）、cookies（pipeline.CookieSource）：调用方给的识别配置和 YouTube 登录状态来源，
    原样交给 process_job，传了就不读设置和钥匙；不传时按设置走。信息跟进文件夹（tracking.process_item）还接不了这两项，
    传了它们又有信息跟进文件夹时整批不开始，抛 ValueError，免得那几条悄悄按设置走。"""
    def report(kw: dict) -> None:
        if progress_cb:
            progress_cb(kw)

    total = sum(len(item["rows"]) for item in items)
    counts = {"ok": 0, "waiting": 0, "failed": 0, "no_content": 0, "skipped": 0, "stopped": False}
    reserve = reserve or (lambda folder: contextlib.nullcontext())
    given = {k: v for k, v in (("asr_config", asr_config), ("cookies", cookies)) if v is not None}
    if given and any(item["kind"] == "track" for item in items):
        raise ValueError("信息跟进文件夹还不能用调用方给的识别配置或登录状态来源（tracking.process_item 不接这两项）")
    # 语音识别没配好（没选识别服务、缺地址或 key……）：整批不开始，等转写的行原样留着，原因写进日志和结果
    problem = local_asr.unavailable_reason() if asr_config is None else local_asr.unavailable_reason(asr_config)
    if problem:
        counts["waiting"] = total
        counts["asr_unavailable"] = problem
        report({"log": f"转写批次没有开始：{problem}。{total} 条等转写的条目留着，配好语音识别后再开始",
                "stage": "done", "current": 0, "total": total})
        return counts
    gate = contextlib.ExitStack()
    try:
        gate.enter_context(llm_gate.hold_for(llm["backend"], llm.get("api_base", ""), stop_flag,
                                             on_wait=lambda: report({"log": f"⏳ {llm_gate.WAIT_MESSAGE}"})))
    except pipeline.Stopped:
        report({"log": "收到停止指令，转写批次还没开始（一直在等 Ollama）", "stage": "stopped"})
        counts["stopped"] = True
        return counts
    try:
        report({"log": f"转写批次：{total} 条，{len(items)} 个文件夹", "stage": "overview", "current": 0, "total": total})
        done = 0
        for item in items:
            _wait_if_paused(pause_flag, stop_flag, report)
            if stop_flag and stop_flag():
                counts["stopped"] = True
                break
            folder = item["folder"]
            report({"log": f"文件夹：{os.path.basename(folder)}（{len(item['rows'])} 条）", "current": done, "total": total})
            try:
                with reserve(folder):
                    if item["kind"] == "track":
                        got = _run_track_folder(item, llm=llm, max_chars=max_chars, stop_flag=stop_flag, report=report,
                                                pause_flag=pause_flag)
                    else:
                        got = _run_pipeline_folder(item, llm=llm, max_chars=max_chars, overall_model=overall_model,
                                                   stop_flag=stop_flag, report=report, pause_flag=pause_flag,
                                                   given=given)
            except FolderBusy:
                counts["skipped"] += len(item["rows"])
                report({"log": "  ⚠️ 这个文件夹正被别的任务使用，这次跳过，等转写的条目留着"})
                continue
            except pipeline.Stopped:
                counts["stopped"] = True
                break
            except core_manifest.ManifestCorrupt as e:
                counts["failed"] += len(item["rows"])
                report({"log": f"  ❌ {e}"})
                continue
            for k in ("ok", "waiting", "failed", "no_content"):
                counts[k] += got[k]
            done += len(item["rows"])
            if got["stopped"]:
                counts["stopped"] = True
                break
    finally:
        gate.close()
    report({"log": (f"转写批次{'已停止' if counts['stopped'] else '完成'}：成功 {counts['ok']} 条，"
                    f"还在等转写 {counts['waiting']} 条，没有内容 {counts['no_content']} 条，失败 {counts['failed']} 条"
                    + (f"，跳过 {counts['skipped']} 条" if counts["skipped"] else "")),
            "stage": "stopped" if counts["stopped"] else "done"})
    return counts
