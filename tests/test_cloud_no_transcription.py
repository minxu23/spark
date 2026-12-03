"""Spark Cloud 先不处理需要转写的节目（用户 2026-12-03 定）。

转写（以及以后的 TTS）要不要做成公共服务、怎么部署，用户先跟管理员商量；在那之前云端一律不转写，
只处理有文字或有字幕的内容。这里核对：

现状（改之前就是这样，这批不动，测试留作证据）：
- 没字幕的 YouTube 条目：只问一次字幕，不下载音频，记成等转写；下一轮不再选中、不再问字幕、不占名额，
  有字幕的新内容照常处理。jobs 表计入 waiting。
- 只有音频的 RSS 播客：Spark 不认音频附件，按文字处理：简介够长就用简介；不够长去网页找文字，找不到记成失败，
  下一轮再试（排在新内容后面，不挤掉新内容）。不会变成等转写，也不下载音频。

这一批改的：
- 配了转写（asr_api_base、asr_model、SPARK_CLOUD_ASR_API_KEY）也一律关着：policy 交出 ASR_OFF，
  worker 和 admin init 提示一句「Spark Cloud 暂不支持转写，转写配置被忽略」，不报错退出。
- 播客订阅一期都没成功、只有等转写的：不再一轮接一轮往回翻整个频道。
- admin subscription add 加只有音频的 RSS 播客时提醒一句；判断不出来不提醒。

数据根目录在 tmp_path。不联网，不碰 ~/.spark 和真实笔记库，不起子进程。
"""

from __future__ import annotations

import io
import os
import sys
from types import SimpleNamespace

import pytest

from apps.summit import local_asr, pipeline
from cloud import config
from cloud.__main__ import main
from cloud.admin import init as admin_init
from cloud.processing import policy, seam
from cloud.public import library
from cloud.public import subscriptions as public_subs
from cloud.worker import env_keys
from cloud.worker import main as worker_main
from core import manifest as core_manifest
from tests.test_cloud_processing import (ASR_KEY, ENV, MODEL_KEY, add_sub, data_root, install_guards, job_rows,  # noqa: F401
                                         make_worker, net, note_files)

YT_URL = "https://www.youtube.com/@demo/videos"
AUDIO_FEED = "https://audio.example.com/podcast.rss"


# ---------------------------------------------------------------- 假的 YouTube：哪几条有字幕由测试定

class YouTube:
    def __init__(self):
        self.entries: list[dict] = []
        self.with_subs: set[str] = set()
        self.subtitle_asks: list[str] = []     # download_subtitle 被问到的视频
        self.asr_calls: list[str] = []         # transcribe_without_captions、local_asr.transcribe
        self.ydl_calls: list[dict] = []        # 真的 yt-dlp（下载音频、取信息）——不该有

    def add(self, n: int, *, subs: bool, day: int) -> str:
        vid = f"vid{n:08d}"
        self.entries.insert(0, {"id": vid, "title": f"视频{n}", "url": f"https://www.youtube.com/watch?v={vid}",
                                "duration": 60, "publish_date": f"202511{day:02d}", "source_type": None})
        if subs:
            self.with_subs.add(vid)
        return vid


@pytest.fixture
def yt(monkeypatch):
    w = YouTube()

    def fetch_playlist(url, light=False, recent=0, *, cookies=None):
        return {"summit_title": "演示频道", "entries": [dict(e) for e in w.entries], "content_type": "series"}

    def download_subtitle(video_id, out_dir, lang_prefs, status=None, *, cookies=None):
        w.subtitle_asks.append(video_id)
        if video_id not in w.with_subs:
            if status is not None:
                status["reason"] = "no_subtitles"
            return None
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{video_id}.zh.vtt")
        cues = "".join(f"00:00:{i * 5:02d}.000 --> 00:00:{i * 5 + 4:02d}.000\n这是第 {i} 句有字幕的内容，讲了一些事情。\n\n"
                       for i in range(10))
        with open(path, "w", encoding="utf-8") as f:
            f.write("WEBVTT\n\n" + cues)
        return {"lang": "zh", "path": path, "description": "", "upload_date": "20251101", "kind": "manual"}

    def no_asr(*a, **k):
        w.asr_calls.append(str(a[:1]))
        raise AssertionError("调了转写")

    def no_ydl(opts, *a, **k):
        w.ydl_calls.append(dict(opts))
        raise AssertionError("起了 yt-dlp（下载音频或取信息）")

    monkeypatch.setattr(pipeline, "fetch_playlist", fetch_playlist)
    monkeypatch.setattr(pipeline, "download_subtitle", download_subtitle)
    monkeypatch.setattr(pipeline, "transcribe_without_captions", no_asr)
    monkeypatch.setattr(local_asr, "transcribe", no_asr)
    monkeypatch.setattr(pipeline, "_youtube_dl", no_ydl)
    monkeypatch.setattr(pipeline, "_ydl", no_ydl)
    return w


def _rows(sub) -> dict:
    return core_manifest.load(sub["folder"])["entries"]


def _no_asr_traffic(net, yt) -> None:
    assert yt.asr_calls == [] and yt.ydl_calls == []
    assert not [r for r in net.requests if r[0] == "asr"] and net.asr_keys == []


# ---------------------------------------------------------------- 现状：没字幕的 YouTube 条目

@pytest.mark.parametrize("kind", ["track", "podcast"])
@pytest.mark.parametrize("asr", [False, True])
def test_没字幕的YouTube条目_记成等转写_不下载音频_下一轮不再选中_不占名额(data_root, net, yt, monkeypatch, kind, asr):
    """asr=True：worker 配了转写，也一样不转写（这批改的）；asr=False：没配转写时的现状。"""
    yt.add(1, subs=False, day=1)
    yt.add(2, subs=False, day=2)
    sub = add_sub(data_root, YT_URL, "演示频道", kind, source_type="youtube")
    g = install_guards(monkeypatch)

    r1 = make_worker(data_root, max_items=2, asr=asr).run_once()[0]
    assert (r1["found"], r1["selected"], r1["processed"], r1["waiting"], r1["failed"]) == (2, 2, 0, 2, 0), r1
    rows = _rows(sub)
    assert len(rows) == 2 and all(core_manifest.awaiting_transcription(r) for r in rows.values())
    assert all(r["error"].startswith(core_manifest.WAIT_ERROR) for r in rows.values())
    assert sorted(yt.subtitle_asks) == ["vid00000001", "vid00000002"]   # 每条只问了一次字幕

    # 来了一条有字幕的新视频：下一轮只选它，等转写的两条不再选中、不再问字幕
    yt.add(3, subs=True, day=3)
    r2 = make_worker(data_root, max_items=1, asr=asr).run_once()[0]
    assert (r2["found"], r2["selected"], r2["processed"], r2["waiting"]) == (1, 1, 1, 0), r2
    assert yt.subtitle_asks[2:] == ["vid00000003"]
    assert _rows(sub)["vid00000003"]["ok"] is True

    # 再一轮：什么都不选
    r3 = make_worker(data_root, max_items=1, asr=asr).run_once()[0]
    assert (r3["found"], r3["selected"]) == (0, 0), r3
    assert len(yt.subtitle_asks) == 3
    assert all(core_manifest.awaiting_transcription(_rows(sub)[v]) for v in ("vid00000001", "vid00000002"))

    _no_asr_traffic(net, yt)
    assert g.hits == [] and g.spawned == []
    jobs_ = job_rows(data_root)
    assert sum(j["waiting"] for j in jobs_) == 2 and {j["status"] for j in jobs_} == {"ok"}


def test_播客_一期都没成功_只有等转写_不往回翻整个频道(data_root, net, yt, monkeypatch):
    """原来：newer_than_processed 只认成功的那期，一期都没成功时判断不了，每轮往回翻 max_items 期、
    又记成等转写（每期问一次字幕）。现在把等转写的当成已处理的来划线。"""
    for n in range(1, 7):
        yt.add(n, subs=False, day=n)
    sub = add_sub(data_root, YT_URL, "演示频道", "podcast", source_type="youtube")
    install_guards(monkeypatch)

    r1 = make_worker(data_root, max_items=2).run_once()[0]
    assert (r1["selected"], r1["waiting"]) == (2, 2), r1
    assert set(_rows(sub)) == {"vid00000006", "vid00000005"}   # 最新的两期

    r2 = make_worker(data_root, max_items=2).run_once()[0]
    assert r2["selected"] == 0, r2
    assert set(_rows(sub)) == {"vid00000006", "vid00000005"}
    assert len(yt.subtitle_asks) == 2

    # 更新的一期来了，照常做
    yt.add(7, subs=True, day=7)
    r3 = make_worker(data_root, max_items=2).run_once()[0]
    assert (r3["selected"], r3["processed"]) == (1, 1), r3
    _no_asr_traffic(net, yt)


def test_播客_有成功的一期时_不改find_new的结果(data_root, net, yt):
    yt.add(1, subs=True, day=1)
    yt.add(2, subs=False, day=2)
    sub = add_sub(data_root, YT_URL, "演示频道", "podcast", source_type="youtube")
    make_worker(data_root, max_items=5).run_once()
    from apps.summit import tracking
    entries = [dict(e) for e in yt.entries]
    assert seam._podcast_new(sub, entries) == tracking.find_new(sub, entries, only_newer=True)


# ---------------------------------------------------------------- 现状：只有音频的 RSS 播客

def _audio_rss(items: list[tuple[str, str, str]]) -> bytes:
    """(标题, 链接, 日期)；每期只有一句简介和一个音频附件。"""
    body = "".join(
        f"""<item><title>{t}</title><link>{link}</link><guid>{link}</guid><pubDate>{d}</pubDate>
<description>本期节目简介。</description>
<enclosure url="{link}.mp3" length="123456" type="audio/mpeg"/></item>""" for t, link, d in items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>音频播客</title><link>https://audio.example.com/</link>
<language>zh-cn</language>{body}</channel></rss>""".encode("utf-8")


def test_只有音频的RSS播客_不下载音频_不转写_取不到文字记成失败_不挤掉新内容(data_root, net, yt, monkeypatch):
    from email.utils import formatdate
    old = ("第一期", "https://audio.example.com/ep/1", formatdate(1764000000, usegmt=True))
    net.feeds[AUDIO_FEED] = _audio_rss([old])
    sub = add_sub(data_root, AUDIO_FEED, "音频播客", "podcast", source_type="rss")
    g = install_guards(monkeypatch)

    r1 = make_worker(data_root, max_items=1).run_once()[0]
    assert (r1["selected"], r1["processed"], r1["failed"], r1["waiting"]) == (1, 0, 1, 0), r1
    row = next(iter(_rows(sub).values()))
    assert not row["ok"] and not core_manifest.awaiting_transcription(row)
    assert not [u for k, u in net.requests if u.endswith(".mp3")]   # 没碰音频附件

    # 新的一期带文字稿（网页上有正文）：名额只有 1，先做新的，失败过的那期排在后面
    new = ("第二期", "https://audio.example.com/ep/2", formatdate(1764000000 + 86400, usegmt=True))
    net.feeds[AUDIO_FEED] = _audio_rss([new, old])
    net.pages[new[1]] = ("<html><body><article>" + "".join(
        f"<p>第二期的文字稿第 {i} 段，内容足够长，可以当成正文来处理，这里再多写几句话，说明背景和结论。</p>"
        for i in range(8)) + "</article></body></html>").encode("utf-8")
    r2 = make_worker(data_root, max_items=1).run_once()[0]
    assert (r2["found"], r2["selected"], r2["processed"]) == (2, 1, 1), r2
    assert any(r.get("ok") and r["entry"]["title"] == "第二期" for r in _rows(sub).values())

    _no_asr_traffic(net, yt)
    assert g.hits == [] and g.spawned == []


# ---------------------------------------------------------------- 配置：转写一律关着

def test_policy_转写项一律忽略_verify拒开着的转写():
    p = policy.build(model="m", asr_api_base="https://asr.example.com/v1", asr_model="w", env=ENV)
    assert p.asr == policy.ASR_OFF and not p.asr.enabled
    p = policy.build(model="m", asr_model="w", env=ENV)   # 原来：给了模型名没给地址要报错
    assert p.asr == policy.ASR_OFF
    on = policy.Policy(model=p.model, asr=policy.ASRSettings(backend=policy.ASR_BACKEND,
                                                             api_base="https://asr.example.com/v1",
                                                             model="w", api_key=ASR_KEY))
    with pytest.raises(policy.PolicyError, match="暂不支持转写"):
        policy.verify(on)
    assert seam.asr_config(on.asr).backend == "" and not seam.asr_config(on.asr).allow_cloud_upload
    assert seam.ALLOW_ASR is False


def test_asr_ignored_items_只写项名_不写钥匙():
    assert policy.asr_ignored_items(env={}) == []
    assert policy.asr_ignored_items(asr_api_base=" ", asr_model="", env={policy.ENV_ASR_KEY: "  "}) == []
    got = policy.asr_ignored_items(asr_api_base="https://a.example.com", asr_model="w", env={policy.ENV_ASR_KEY: ASR_KEY})
    assert got == ["asr_api_base", "asr_model", policy.ASR_KEY_LABEL]
    assert ASR_KEY not in repr(got)


def test_worker_配了转写_提示一句_照常组配置_不带钥匙(tmp_path):
    keys = env_keys.WorkerKeys(openrouter=MODEL_KEY, asr=ASR_KEY)
    cfg = config.load(SimpleNamespace(data_root=str(tmp_path), model="m"), {})
    logs: list[str] = []
    args = SimpleNamespace(asr_api_base="https://asr.example.com/v1", asr_model="w")
    st = worker_main.settings(cfg, args, {}, keys=keys, log=logs.append)
    assert st.policy.asr == policy.ASR_OFF
    assert len(logs) == 1 and policy.ASR_IGNORED_NOTICE in logs[0]
    assert ASR_KEY not in logs[0] and MODEL_KEY not in logs[0] and "asr.example.com" not in logs[0]
    # 只有钥匙也提示
    logs.clear()
    worker_main.settings(cfg, None, {}, keys=keys, log=logs.append)
    assert logs == [f"{policy.ASR_IGNORED_NOTICE}（{policy.ASR_KEY_LABEL}）"]
    # 没配不提示
    logs.clear()
    worker_main.settings(cfg, None, {}, keys=env_keys.WorkerKeys(openrouter=MODEL_KEY), log=logs.append)
    assert logs == []


def test_worker入口_配了转写_不报错退出_跑一轮(tmp_path, capsys, net):
    root = tmp_path / "data"
    root.mkdir()
    code = main(["worker", "--data-root", str(root), "--once", "--model", "m",
                 "--asr-api-base", "https://127.0.0.1/v1", "--asr-model", "w"], env=dict(ENV))
    err = capsys.readouterr().err
    assert code == 0, err
    assert policy.ASR_IGNORED_NOTICE in err and ASR_KEY not in err and MODEL_KEY not in err


def _run_init(root, *extra, env=None):
    out, err = io.StringIO(), io.StringIO()
    old = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    try:
        code = main(["admin", "init", "--data-root", str(root), *extra], env={} if env is None else env)
    finally:
        sys.stdout, sys.stderr = old
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("extra, env, shown", [
    (["--asr-api-base", "http://127.0.0.1/v1", "--asr-model", "bad model"], {}, "asr_api_base、asr_model"),
    (["--asr-model", "w"], {}, "asr_model"),
    ([], {"SPARK_CLOUD_ASR_API_BASE": "https://asr.example.com/v1"}, "asr_api_base"),
    ([], {policy.ENV_ASR_KEY: ASR_KEY}, policy.ASR_KEY_LABEL),
])
def test_admin_init_配了转写_提示一句_不报错_不写进cloud_json(tmp_path, extra, env, shown):
    root = tmp_path / "data"
    code, out, err = _run_init(root, "--domain", "spark.example.com", *extra, "--apply", env=env)
    assert code == 0, err
    assert f"{policy.ASR_IGNORED_NOTICE}（{shown}）" in out
    text = (root / "cloud.json").read_text(encoding="utf-8")
    assert "asr" not in text
    assert ASR_KEY not in out + err + text


def test_admin_init_没配转写_不提示(tmp_path):
    code, out, err = _run_init(tmp_path / "data", "--domain", "spark.example.com")
    assert code == 0, err
    assert policy.ASR_IGNORED_NOTICE not in out + err
    assert admin_init.asr_notice(config.WorkerConfig(), {}) == ""


# ---------------------------------------------------------------- admin subscription add 的提醒

def test_audio_only_hint():
    audio = [{"source_type": "rss", "rss_content_html": "<p>本期节目简介。</p>"}] * 3
    text = [{"source_type": "rss", "rss_content_html": "<p>" + "很长的正文。" * 40 + "</p>"}]
    assert seam.audio_only_hint(audio) is True
    assert seam.audio_only_hint(audio + text) is False                    # 有一期带正文：判断不出来
    assert seam.audio_only_hint([]) is False
    assert seam.audio_only_hint([{"source_type": None, "id": "vid"}]) is False   # YouTube：要逐条问才知道
    assert seam.audio_only_hint([{"source_type": "substack"}]) is False


def test_admin_加只有音频的RSS播客_提醒一句_照样加上(tmp_path, capsys, net):
    from email.utils import formatdate
    root = tmp_path / "data"
    root.mkdir()
    net.feeds[AUDIO_FEED] = _audio_rss([("第一期", "https://audio.example.com/ep/1", formatdate(1764000000, usegmt=True))])
    assert main(["admin", "--data-root", str(root), "sub", "add", AUDIO_FEED, "--kind", "podcast"], env={}) == 0
    out = capsys.readouterr().out
    assert "已加" in out and seam.AUDIO_ONLY_NOTICE in out
    assert "需要转写，Spark Cloud 暂不处理" in seam.AUDIO_ONLY_NOTICE
    assert len(public_subs.list_all(library.locate(str(root)))) == 1


def test_admin_加订阅_判断不出来或不是播客_不提醒(tmp_path, capsys, net):
    from email.utils import formatdate
    from tests.test_cloud_processing import _items, _rss
    root = tmp_path / "data"
    root.mkdir()
    base = ["admin", "--data-root", str(root), "sub", "add"]
    net.feeds[AUDIO_FEED] = _audio_rss([("第一期", "https://audio.example.com/ep/1", formatdate(1764000000, usegmt=True))])
    net.feeds["https://pod.example.com/rss"] = _rss("有文字稿的播客", _items("单集", "pod.example.com", 2))
    assert main(base + ["https://pod.example.com/rss", "--kind", "podcast"], env={}) == 0      # 有正文
    assert main(base + [AUDIO_FEED, "--kind", "track"], env={}) == 0                            # 信息订阅
    assert main(base + [AUDIO_FEED, "--kind", "podcast", "--name", "x", "--source-type", "rss"], env={}) == 0  # 没探
    out = capsys.readouterr().out
    assert seam.AUDIO_ONLY_NOTICE not in out and out.count("已加") == 3


def test_播客_成功的那期换了id_仍按它划线_不藏中间的单集(data_root, net, yt, monkeypatch):
    """审查建议 A：成功的那期在源里换了 id（链接没变）时，_podcast_new 也要认出它，不改按等转写的那期划线。"""
    from apps.summit import tracking
    yt.add(1, subs=True, day=1)
    sub = add_sub(data_root, YT_URL, "演示频道", "podcast", source_type="youtube")
    make_worker(data_root, max_items=5).run_once()
    yt.add(3, subs=False, day=3)
    make_worker(data_root, max_items=5).run_once()
    assert core_manifest.awaiting_transcription(_rows(sub)["vid00000003"])
    # 处理记录里第 1 期挂在旧 id 下（源里的 id 换了，链接不变）；源里补出一期第 2 天的、从没试过的
    def rename(m):
        m["entries"]["oldid0000001"] = m["entries"].pop("vid00000001")
    core_manifest.update(sub["folder"], rename, create=False, locks_dir=library.locate(str(data_root)).locks_dir)
    yt.entries.insert(1, {"id": "vid00000002", "title": "视频2", "url": "https://www.youtube.com/watch?v=vid00000002",
                          "duration": 60, "publish_date": "20251102", "source_type": None})
    # 换 id 的对法（按链接、标题、日期）由 pipeline.match_moved_entries 定；这里直接让它认出这一对，
    # 只核对 _podcast_new 跟 find_new 用的是同一份对法
    monkeypatch.setattr(pipeline, "match_moved_entries",
                        lambda done, entries: {"vid00000001": "oldid0000001"} if "oldid0000001" in done else {})
    entries = [dict(e) for e in yt.entries]
    want = tracking.find_new(sub, entries, only_newer=True)
    assert "vid00000002" in [e["id"] for e in want]
    assert seam._podcast_new(sub, entries) == want
