"""转写批次（docs/电脑端演进方案.md 决定 12、第五节 T2 的验收条件）。

不联网、不调真模型、不做真识别：字幕下载、语音识别（local_asr.transcribe）、模型（pipeline.summarize）都换成假的。
假识别照真的那样把结果写进缓存（{id}.asr.vtt 加 {id}.asr.json），local_asr.cached 用真的。
"""

import json
import os

import pytest

from apps.summit2md import local_asr, pending_tasks, pipeline, tracking, transcribe_batch
from apps.summit2md import subscriptions_store as store
from core import atomic
from core import manifest as core_manifest

LLM = {"backend": "cli", "api_key": "", "model": "", "api_base": ""}
HOUR = 3600


def _vtt(path, last_seconds):
    lines = ["WEBVTT", ""]
    for t in range(0, int(last_seconds) + 1, 30):
        h, m, s = t // 3600, t % 3600 // 60, t % 60
        lines += [f"{h:02d}:{m:02d}:{s:02d}.000 --> {h:02d}:{m:02d}:{s:02d}.900", f"words at {t}.", ""]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


def _entry(vid, title, duration):
    return {"id": vid, "title": title, "url": f"https://www.youtube.com/watch?v={vid}", "duration": duration,
            "is_raw_session": False}


# 字幕的几种情况：有完整字幕、字幕不完整、刚上传字幕还没生成、没有字幕（长视频、短视频）
CAPTIONED = _entry("capOK000001", "Captioned Talk", HOUR)
PARTIAL = _entry("capPART0001", "Partial Talk", HOUR)
FRESH = _entry("fresh000001", "Fresh Talk", HOUR)
NOCAP = _entry("nocap000001", "Nocap Talk", HOUR)
SHORT = _entry("short000001", "Short Clip", 30)
MIXED = [CAPTIONED, PARTIAL, FRESH, NOCAP, SHORT]


class World:
    def __init__(self, root):
        self.root = root
        self.asr_calls: list[str] = []
        self.silent: set[str] = set()          # 识别出没有人声的
        self.asr_error: dict[str, str] = {}    # 识别抛的别的错
        self.stop_in_summary = False
        self.prompts: list[str] = []

    def download_subtitle(self, video_id, out_dir, lang_prefs, status=None):
        status = status if status is not None else {}
        if video_id == CAPTIONED["id"]:
            return {"lang": "en", "path": _vtt(os.path.join(out_dir, f"{video_id}.en.vtt"), HOUR - 30),
                    "description": "", "upload_date": "20261101", "kind": "auto"}
        if video_id == PARTIAL["id"]:
            return {"lang": "en", "path": _vtt(os.path.join(out_dir, f"{video_id}.en.vtt"), 60),
                    "description": "", "upload_date": "20261101", "kind": "auto"}
        if video_id == FRESH["id"]:
            status.update(reason="captions_pending", upload_date="20261129")
            return None
        status["reason"] = "no_subtitles"
        return None

    def transcribe(self, video_id, url, cache_dir, *, youtube_dl=None, title="", stop_flag=None):
        self.asr_calls.append(video_id)
        if video_id in self.silent:
            raise RuntimeError(local_asr.NO_SPEECH)
        if video_id in self.asr_error:
            raise RuntimeError(self.asr_error[video_id])
        duration = 30 if video_id == SHORT["id"] else HOUR - 30
        _vtt(os.path.join(cache_dir, f"{video_id}.asr.vtt"), duration)
        atomic.write_json(os.path.join(cache_dir, f"{video_id}.asr.json"),
                          {"lang": "en", "model": "asr_server:fake", "backend": "asr_server"})
        return local_asr.cached(video_id, cache_dir)

    def summarize(self, prompt, *a, **k):
        self.prompts.append(prompt)
        if self.stop_in_summary:
            raise pipeline.Stopped("用户停止了任务")
        return "TLDR: s\n- p"


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(str(tmp_path / "Spark"))
    os.makedirs(w.root)
    monkeypatch.setattr(pipeline, "download_subtitle", w.download_subtitle)
    monkeypatch.setattr(local_asr, "transcribe", w.transcribe)
    monkeypatch.setattr(local_asr, "unavailable_reason", lambda cfg=None: "")
    monkeypatch.setattr(local_asr, "active_source", lambda: ("语音识别服务", "假模型"))
    monkeypatch.setattr(pipeline, "summarize", w.summarize)
    monkeypatch.setattr(store, "STORE_PATH", str(tmp_path / "subscriptions.json"))
    return w


def _job(world, entries, *, content_type="summit", title="Conf", **kw):
    return pipeline.process_job(
        summit_title=title, source_url="https://www.youtube.com/playlist?list=t", entries=[dict(e) for e in entries],
        output_base_dir=world.root, backend="cli", api_key="", model="", lang_prefs=["en"], do_summary=True,
        content_type=content_type, progress_cb=lambda kw: None, **kw)


def _rows(folder):
    return core_manifest.load(folder)["entries"]


def _batch(world, **kw):
    logs = []
    got = transcribe_batch.run(transcribe_batch.scan([world.root]), llm=LLM,
                               progress_cb=lambda d: logs.append(d.get("log") or ""), **kw)
    return got, logs


# ---------------------------------------------------------------- 普通处理

def test_mixed_batch_waits_only_for_missing_or_incomplete_captions(world):
    result = _job(world, MIXED)
    folder = result["output_dir"]
    rows = _rows(folder)
    assert rows[CAPTIONED["id"]]["ok"] is True                       # 有字幕的不等转写
    assert core_manifest.WAIT_KEY not in rows[CAPTIONED["id"]]
    for vid in (PARTIAL["id"], NOCAP["id"], SHORT["id"]):            # 字幕不完整、没有字幕（短视频也算）进等转写
        row = rows[vid]
        assert row["ok"] is False and row["error"].startswith(core_manifest.WAIT_ERROR), row
        assert row[core_manifest.WAIT_KEY] == {
            "do_summary": True, "do_speech_script": False, "speech_lang_mode": "bilingual",
            "summary_length": "medium", "lang_prefs": ["en"], "do_speaker_label": False}
        assert row["entry"]["duration"] == (30 if vid == SHORT["id"] else HOUR)
    fresh = rows[FRESH["id"]]                                        # 刚上传、字幕还没生成的不进
    assert fresh["ok"] is False and core_manifest.WAIT_KEY not in fresh
    assert "还没给这个视频生成自动字幕" in fresh["error"]
    assert world.asr_calls == []                                     # 普通处理不识别
    assert {e["id"] for e in result["waiting_entries"]} == {PARTIAL["id"], NOCAP["id"], SHORT["id"]}
    assert [e["id"] for e in result["failed_entries"]] == [FRESH["id"]]   # 等转写的不进「重试失败项」
    assert core_manifest.problems(core_manifest.load(folder), folder) == []


def test_waiting_rows_keep_each_entrys_own_settings(world):
    entry = dict(NOCAP, want_summary=False)
    pipeline.process_job(
        summit_title="Show", source_url="u", entries=[entry], output_base_dir=world.root, backend="cli",
        api_key="", model="", lang_prefs=["zh", "en"], do_summary=True, do_speech_script=True,
        speech_lang_mode="separate", summary_length="long", do_speaker_label=True, content_type="series",
        progress_cb=lambda kw: None)
    row = _rows(os.path.join(world.root, "Show"))[NOCAP["id"]]
    assert row[core_manifest.WAIT_KEY] == {
        "do_summary": False, "do_speech_script": True, "speech_lang_mode": "separate",
        "summary_length": "long", "lang_prefs": ["zh", "en"], "do_speaker_label": True}


def test_waiting_not_in_pending_meetings(world):
    folder = _job(world, MIXED)["output_dir"]
    items = pending_tasks.list_pending(world.root)
    assert len(items) == 1
    ids = {e["id"] for e in items[0]["pending_entries"]}
    assert ids == {FRESH["id"]}                                      # 只有真正失败的那条
    assert not {PARTIAL["id"], NOCAP["id"], SHORT["id"]} & {e["id"] for e in items[0]["entries"]}
    assert os.path.isdir(folder)


def test_find_new_lists_waiting_as_its_own_category(world):
    folder = _job(world, MIXED, content_type="series", title="Show")["output_dir"]
    sub = {"folder": folder, "kind": "podcast", "url": "https://www.youtube.com/@x"}
    entries = [dict(e) for e in MIXED] + [_entry("brandnew001", "Brand New", HOUR)]
    new = {e["id"] for e in tracking.find_new(sub, entries)}
    waiting = {e["id"] for e in tracking.waiting_entries(sub, entries)}
    assert waiting == {PARTIAL["id"], NOCAP["id"], SHORT["id"]}
    assert not new & waiting                                         # 等转写的不算新内容
    assert new == {FRESH["id"], "brandnew001"}                       # 失败的照旧算（能重试）


# ---------------------------------------------------------------- 队列和接口给的数

def test_queue_is_rebuilt_from_manifests_after_restart(world):
    folder = _job(world, MIXED)["output_dir"]
    # 「重启」：内存里什么都没有，只从磁盘上的处理记录扫
    items = transcribe_batch.scan([world.root])
    assert [(i["folder"], i["kind"]) for i in items] == [(os.path.realpath(folder), "summit")]
    assert set(items[0]["rows"]) == {PARTIAL["id"], NOCAP["id"], SHORT["id"]}
    info = transcribe_batch.describe(items)
    assert info == {"count": 3, "seconds": 2 * HOUR + 30, "unknown": 0, "text": "3 条等转写，共 2.0 小时"}
    # 重启后还能跑
    got, _ = _batch(world)
    assert got["ok"] == 3 and transcribe_batch.scan([world.root]) == []


def test_describe_says_how_many_durations_are_unknown():
    rows = {"a": {"ok": False, "entry": {"duration": 5400}, core_manifest.WAIT_KEY: {}},
            "b": {"ok": False, "entry": {"duration": 0}, core_manifest.WAIT_KEY: {}}}
    assert transcribe_batch.describe([{"folder": "/x", "kind": "track", "rows": rows}])["text"] == \
        "2 条等转写，共 1.5 小时（其中 1 条时长未知）"
    assert transcribe_batch.describe([])["text"] == "没有等转写的条目"


def test_queue_api_and_auto_start_switch(world, monkeypatch):
    from apps.summit2md import server
    from core import settings as core_settings
    _job(world, MIXED)
    monkeypatch.setattr(server, "_transcribe_roots", lambda: [world.root])
    got = server.app.test_client().get("/api/transcribe_queue").get_json()
    assert got["text"] == "3 条等转写，共 2.0 小时" and got["count"] == 3
    assert got["auto"] is False and got["job_id"] is None
    # 自动开始默认关：任务跑完不会自己开始
    assert core_settings.get("asr.auto_transcribe") is False
    started = []
    monkeypatch.setattr(server, "_start_transcribe_batch", lambda: started.append(1) or ({}, 200))
    server._maybe_auto_transcribe()
    assert started == []
    monkeypatch.setattr(core_settings, "get", lambda key: True if key == "asr.auto_transcribe" else None)
    server._maybe_auto_transcribe()
    assert started == [1]


# ---------------------------------------------------------------- 转写批次

def test_batch_transcribes_and_refreshes_folder_outputs(world):
    folder = _job(world, MIXED, content_type="series", title="Show")["output_dir"]
    index = os.path.join(folder, "Show.md")
    with open(index, encoding="utf-8") as f:
        assert "Nocap Talk —— ⚠️ 没有字幕，等转写" in f.read()       # 索引页里先列成没做成的
    world.silent = {SHORT["id"]}
    got, logs = _batch(world)
    assert sorted(world.asr_calls) == sorted([PARTIAL["id"], NOCAP["id"], SHORT["id"]])
    assert got["ok"] == 2 and got["no_content"] == 1 and got["waiting"] == 0
    rows = _rows(folder)
    for vid in (PARTIAL["id"], NOCAP["id"]):
        assert rows[vid]["ok"] is True and rows[vid]["entry"]["sub_kind"] == "asr"
        assert core_manifest.WAIT_KEY not in rows[vid]
        assert os.path.isfile(os.path.join(folder, rows[vid]["note_relative_path"]))   # 单集小结写了
    assert set(rows[NOCAP["id"]].keys()) >= {"summary", "relative_path"}
    manifest = core_manifest.load(folder)
    assert {PARTIAL["id"], NOCAP["id"]} <= set(manifest.get("summary_merged_ids") or [])   # 节目总结并进去了
    with open(index, encoding="utf-8") as f:
        text = f.read()
    assert "等转写" not in text and "Nocap Talk" in text and "Partial Talk" in text      # 索引页刷新了
    assert transcribe_batch.scan([world.root]) == []


def test_short_video_without_speech_is_never_listed_again(world):
    folder = _job(world, [SHORT], content_type="series", title="Show")["output_dir"]
    world.silent = {SHORT["id"]}
    _batch(world)
    row = _rows(folder)[SHORT["id"]]
    assert row["ok"] is False and row["no_content"] is True and core_manifest.WAIT_KEY not in row
    sub = {"folder": folder, "kind": "podcast", "url": "https://www.youtube.com/@x"}
    assert tracking.find_new(sub, [dict(SHORT)]) == []
    assert tracking.waiting_entries(sub, [dict(SHORT)]) == []
    assert transcribe_batch.scan([world.root]) == []


def test_finalize_row_persists_no_content(world):
    """以前 finalize_row 不带 no_content：没有人声的短视频每次检查都又列成新内容。"""
    world.silent = {SHORT["id"]}
    result = _job(world, [SHORT], allow_asr=True)
    with open(os.path.join(result["output_dir"], ".manifest.json"), encoding="utf-8") as f:
        row = json.load(f)["entries"][SHORT["id"]]
    assert row["no_content"] is True
    assert row["error"] == "这个短视频没有字幕，也没有识别出人声；不会再列出来"


def test_rerun_after_interrupted_tidy_does_not_recognise_again(world):
    folder = _job(world, [NOCAP])["output_dir"]
    world.stop_in_summary = True                     # 识别完、整理（写小结）时被停
    got, _ = _batch(world)
    assert got["stopped"] is True and world.asr_calls == [NOCAP["id"]]
    assert core_manifest.awaiting_transcription(_rows(folder)[NOCAP["id"]])   # 没存，还在等转写
    assert os.path.isfile(os.path.join(folder, ".cache", "subtitles", f"{NOCAP['id']}.asr.vtt"))
    world.stop_in_summary = False
    got, _ = _batch(world)
    assert got["ok"] == 1
    assert world.asr_calls == [NOCAP["id"]]          # 第二次直接用缓存，没再识别
    assert _rows(folder)[NOCAP["id"]]["ok"] is True


def test_recognition_failure_keeps_row_waiting(world):
    folder = _job(world, [NOCAP])["output_dir"]
    world.asr_error = {NOCAP["id"]: "连不上识别服务"}
    got, _ = _batch(world)
    row = _rows(folder)[NOCAP["id"]]
    assert got["waiting"] == 1 and core_manifest.awaiting_transcription(row)
    assert "连不上识别服务" in row["error"]


def test_batch_without_asr_backend_says_so_and_keeps_rows_waiting(world, monkeypatch):
    """T3：项目里不跑识别模型。没选识别服务（含旧设置里的本机识别）时整批不开始，原因写清楚，等转写的行原样留着。"""
    from apps.summit2md import asr_backends
    from core import settings as core_settings
    folder = _job(world, [NOCAP, SHORT])["output_dir"]
    before = _rows(folder)
    # 换回真的检查（fixture 把它换成了「能用」）；设置是空的，ffmpeg 当作有
    monkeypatch.setattr(local_asr, "unavailable_reason",
                        lambda cfg=None: asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg"))
    assert core_settings.load()["asr"]["backend"] == ""
    gate = []
    monkeypatch.setattr(transcribe_batch.llm_gate, "hold_for", lambda *a, **k: gate.append(1))
    got, logs = _batch(world)
    assert got["asr_unavailable"] == asr_backends.NOT_CONFIGURED
    assert got["waiting"] == 2 and got["ok"] == 0 and got["failed"] == 0 and got["stopped"] is False
    assert logs[-1] == f"转写批次没有开始：{asr_backends.NOT_CONFIGURED}。2 条等转写的条目留着，配好语音识别后再开始"
    assert world.asr_calls == [] and world.prompts == [] and gate == []   # 不识别、不调模型、不占 Ollama 闸门
    assert _rows(folder) == before                                        # 处理记录一个字没动
    assert len(transcribe_batch.scan([world.root])[0]["rows"]) == 2
    # 打开了自动转写也不自己开始（手动开始时才说明原因）
    from apps.summit2md import server
    started = []
    monkeypatch.setattr(server, "_start_transcribe_batch", lambda: started.append(1) or ({}, 200))
    monkeypatch.setattr(core_settings, "get", lambda key: True if key == "asr.auto_transcribe" else None)
    server._maybe_auto_transcribe()
    assert started == []


def test_batch_holds_ollama_gate_and_honours_stop(world, monkeypatch):
    import contextlib
    _job(world, [NOCAP])
    calls = []

    @contextlib.contextmanager
    def fake_hold(backend, api_base="", stop_flag=None, on_wait=None):
        calls.append((backend, api_base))
        on_wait()
        yield

    monkeypatch.setattr(transcribe_batch.llm_gate, "hold_for", fake_hold)
    got, logs = _batch(world, stop_flag=lambda: True)
    assert calls == [("cli", "")]
    assert any("等 Ollama 空出来" in line for line in logs)
    assert got["stopped"] is True and world.asr_calls == []
    assert len(transcribe_batch.scan([world.root])[0]["rows"]) == 1   # 停了：等转写的留着


def test_busy_folder_is_skipped(world):
    _job(world, [NOCAP])

    def busy(folder):
        raise transcribe_batch.FolderBusy(folder)

    got, logs = _batch(world, reserve=busy)
    assert got["skipped"] == 1 and world.asr_calls == []
    assert any("正被别的任务使用" in line for line in logs)


# ---------------------------------------------------------------- 信息跟进

def _track_sub(world):
    folder = os.path.join(world.root, store.TRACK_DIRNAME, "频道")
    os.makedirs(folder)
    return {"id": "s1", "folder": folder, "name": "频道", "kind": "track", "url": "https://www.youtube.com/@x"}


def test_tracking_records_waiting_then_batch_transcribes(world):
    sub = _track_sub(world)
    res = tracking.process_item(sub, dict(NOCAP), llm=LLM, summary_length="short", max_chars=20000)
    assert res["ok"] is False and res["waiting"] is True and world.asr_calls == [] and world.prompts == []
    row = _rows(sub["folder"])[NOCAP["id"]]
    assert row["error"] == core_manifest.WAIT_ERROR and row["entry"]["duration"] == HOUR
    assert row[core_manifest.WAIT_KEY]["summary_length"] == "short"
    assert tracking.find_new(sub, [dict(NOCAP)]) == []
    items = transcribe_batch.scan([world.root])
    assert [(i["kind"], set(i["rows"])) for i in items] == [("track", {NOCAP["id"]})]
    got, _ = _batch(world)
    assert got["ok"] == 1 and world.asr_calls == [NOCAP["id"]]
    row = _rows(sub["folder"])[NOCAP["id"]]
    assert row["ok"] is True and core_manifest.WAIT_KEY not in row
    assert os.path.isfile(os.path.join(sub["folder"], row["relative_path"]))


def test_tracking_short_silent_video_becomes_no_content(world):
    sub = _track_sub(world)
    tracking.process_item(sub, dict(SHORT), llm=LLM, summary_length="medium", max_chars=20000)
    world.silent = {SHORT["id"]}
    got, _ = _batch(world)
    row = _rows(sub["folder"])[SHORT["id"]]
    assert got["no_content"] == 1 and row["no_content"] is True and not core_manifest.awaiting_transcription(row)
    assert tracking.find_new(sub, [dict(SHORT)]) == []


def test_track_run_batch_reports_waiting_not_failed(world, monkeypatch):
    sub = _track_sub(world)
    monkeypatch.setattr(tracking, "list_entries", lambda s: {"entries": [dict(NOCAP)]})
    got = tracking.run_batch([(sub, [NOCAP["id"]])], output_dir=world.root, llm=LLM, make_brief=False)
    assert got["failed"] == [] and [w["id"] for w in got["waiting"]] == [NOCAP["id"]]


# ---------------------------------------------------------------- 复查后补的（中 1、中 2、低 2、低 3）

def test_phone_episode_does_not_replace_waiting_row(world):
    """手机处理了字幕不完整的一期交来：电脑不收，等转写的行和设置不变，也不写文件。"""
    folder = _job(world, [PARTIAL], content_type="series", title="Show")["output_dir"]
    before = _rows(folder)[PARTIAL["id"]]
    entry = dict(PARTIAL, publish_date="20261101")
    text = tracking.save_episode(folder, entry, {"tldr": "手机", "body": "- 手机"}, [(0.0, "Hi.")], "en",
                                 speech={"text": "Hi.", "mode": "original"})
    assert text == "这一期在电脑上等转写，转写完会同步到手机"
    after = _rows(folder)[PARTIAL["id"]]
    assert after == before and core_manifest.awaiting_transcription(after)
    assert not os.listdir(os.path.join(folder, "transcripts"))
    assert not os.path.isdir(os.path.join(folder, "speech")) or not os.listdir(os.path.join(folder, "speech"))


def _grouped_conference(world):
    from apps.summit2md import recorded_content, recording_batch, recording_guide
    url = "https://future.example/2031/recordings"
    tracks = [{"id": f"track-{g}", "title": f"Theme {g}", "count": 2, "entries": [
        {"id": f"grp{g}000000{i}", "title": f"Talk {g}-{i}", "duration": HOUR, "is_raw_session": False,
         "url": f"https://www.youtube.com/watch?v=grp{g}000000{i}"} for i in range(2)]} for g in range(2)]
    data = recorded_content.normalize_directory({"summit_title": "Future Conference", "source_url": url,
                                                 "recorded_tracks": tracks})
    recording_guide.save(data, world.root)
    entries = [dict(e, index=len(t["entries"]) * g + i + 1)
               for g, t in enumerate(data["recorded_tracks"]) for i, e in enumerate(t["entries"])]
    plan = recording_batch.partition(world.root, "Future Conference", entries)
    recording_batch.process_job(
        batches=plan["batches"], batch_root=plan["root"], summit_title=plan["title"], entries=entries,
        output_base_dir=world.root, source_url=url, backend="cli", api_key="", model="", lang_prefs=["en"],
        do_summary=True, do_overall_summary=False, progress_cb=lambda kw: None)
    return plan


def test_grouped_conference_batch_refreshes_conference_summary_not_folder_summary(world, monkeypatch):
    from apps.summit2md import recording_summaries
    plan = _grouped_conference(world)
    folders = [b["output_dir"] for b in plan["batches"]]
    items = transcribe_batch.scan([world.root])
    assert sorted(len(i["rows"]) for i in items) == [2, 2]     # 大会目录里汇总的那几行不算
    conf_md = os.path.join(plan["root"], os.path.basename(plan["root"]) + ".md")
    with open(conf_md, encoding="utf-8") as f:
        assert "## 大会总结" not in f.read()
    calls = []
    real = recording_summaries.generate
    monkeypatch.setattr(recording_summaries, "generate", lambda **kw: calls.append(kw) or real(**kw))
    world.prompts.clear()
    got, logs = _batch(world)
    assert got["ok"] == 4, logs
    assert sorted(world.asr_calls) == sorted(f"grp{g}000000{i}" for g in range(2) for i in range(2))   # 每条只识别一次
    assert not any(p.startswith("你是大会内容主编") for p in world.prompts)   # 专题文件夹里没按单场大会写总结
    assert len(calls) == 2 and len({c["track_ids"][0] for c in calls}) == 2   # 每个专题各刷新一次
    assert all(len(c["track_ids"]) == 1 for c in calls)
    with open(conf_md, encoding="utf-8") as f:
        assert "## 大会总结" in f.read()                                   # 大会总结刷新了
    for folder in folders:
        manifest = core_manifest.load(folder)
        # 专题文件夹记的 overall_summary 是大会归档拷进来的大专题总结，不是流水线写的
        assert (manifest.get("overall_summary") or "").startswith("<!-- spark-recording-guide -->")
        tops = sorted(n for n in os.listdir(folder) if n.endswith(".md"))
        assert tops == [os.path.basename(folder) + ".md"], tops            # 只有大会归档写的那份同名索引
        assert all(r["ok"] for r in manifest["entries"].values())


def test_track_folder_skips_rows_that_stopped_waiting(world):
    sub = _track_sub(world)
    tracking.process_item(sub, dict(NOCAP), llm=LLM, summary_length="medium", max_chars=20000)
    items = transcribe_batch.scan([world.root])
    # 扫完以后这一行做成了（比如别的任务跑完了）
    with core_manifest.manifest_lock(sub["folder"]):
        m = core_manifest.load(sub["folder"])
        m["entries"][NOCAP["id"]].update(ok=True, error=None, relative_path="x.md")
        m["entries"][NOCAP["id"]].pop(core_manifest.WAIT_KEY)
        core_manifest.save(sub["folder"], m)
    got = transcribe_batch.run(items, llm=LLM)
    assert world.asr_calls == [] and got["ok"] == 0 and got["failed"] == 0
    assert _rows(sub["folder"])[NOCAP["id"]]["relative_path"] == "x.md"


def test_scan_leaves_out_ignored_entries_like_waiting_entries(world):
    sub = _track_sub(world)
    for e in (NOCAP, SHORT):
        tracking.process_item(sub, dict(e), llm=LLM, summary_length="medium", max_chars=20000)
    with open(store.STORE_PATH, "w", encoding="utf-8") as f:
        json.dump([dict(sub, ignored_ids=[SHORT["id"]])], f)
    items = transcribe_batch.scan([world.root])
    assert set(items[0]["rows"]) == {NOCAP["id"]}
    waiting = tracking.waiting_entries(dict(sub, ignored_ids=[SHORT["id"]]), [dict(NOCAP), dict(SHORT)])
    assert [e["id"] for e in waiting] == [NOCAP["id"]]
    assert transcribe_batch.describe(items)["count"] == len(waiting)
