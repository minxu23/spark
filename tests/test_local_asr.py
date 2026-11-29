"""YouTube 没有字幕时的本地语音识别（apps/summit2md/local_asr.py）。不真的跑模型。"""

import json
import os
import subprocess
from unittest import mock

import pytest

from apps.summit2md import local_asr, pipeline
from core.llm import Stopped


def test_上下文只取专有名词_不要链接话题标签和平台名():
    terms = local_asr.context_terms(
        "Opening keynote | AI Now Summit 2026",
        "Mistral's founders discuss data sovereignty with Arthur Mensch. Read more https://mistral.ai/news "
        "#PublicServices #TrustInAI Follow us on LinkedIn @mistralai MistralAIOfficial")
    assert terms == ["AI", "Now", "Summit", "Mistral", "Arthur", "Mensch"]   # 纯数字不要


def _cues(*texts):
    return [(f"00:00:{i:02d}.000 --> 00:00:{i + 1:02d}.000", t) for i, t in enumerate(texts)]


def test_删掉模型在无人讲话处念出的上下文():
    terms = ["Mistral", "AI", "Arthur", "Mensch", "Le", "Chat"]
    cues = _cues("welcome everyone to the summit",
                 "Mistral AI Arthur Mensch", "Le Chat Mistral AI",    # 连续两条全是上下文词：念提示词
                 "today we launch Le Chat for enterprises",
                 "Mistral AI",                                       # 单独一条：真实讲话也会这么说
                 "thank you")
    kept, dropped = local_asr.drop_context_echo(cues, terms)
    assert dropped == 2
    assert [t for _, t in kept] == ["welcome everyone to the summit", "today we launch Le Chat for enterprises",
                                    "Mistral AI", "thank you"]
    # 没有上下文就什么都不删
    assert local_asr.drop_context_echo(cues, []) == (cues, 0)


def test_VTT读写往返_能被字幕整理直接读(tmp_path):
    cues = _cues("hello there", "general kenobi")
    path = str(tmp_path / "x.vtt")
    local_asr.write_vtt(path, cues)
    with open(path) as f:
        assert local_asr.parse_vtt(f.read()) == cues
    assert [t for _, t in pipeline.vtt_to_paragraphs(path)] == ["hello there general kenobi"]


class _FakeYDL:
    """模拟 pipeline._youtube_dl：往 outtmpl 写一个音频文件，返回视频信息。"""
    def __init__(self, info):
        self.info, self.opts = info, None

    def __call__(self, opts):
        self.opts = opts
        fake = self

        class _Ctx:
            def __enter__(self_inner):
                class _Y:
                    def extract_info(self_y, url, download=False):
                        with open(opts["outtmpl"].replace("%(ext)s", "m4a"), "wb") as f:
                            f.write(b"audio")
                        return fake.info
                return _Y()

            def __exit__(self_inner, *a):
                return False
        return _Ctx()


def _fake_run(language="English", texts=("hello world", "Mistral AI Arthur", "Mensch Mistral AI", "bye now")):
    def run(cmd, stop_flag, timeout):
        if "mlx_qwen3_asr" in cmd:
            out = cmd[cmd.index("-o") + 1]
            os.makedirs(out, exist_ok=True)
            local_asr.write_vtt(os.path.join(out, "audio.vtt"), _cues(*texts))
            with open(os.path.join(out, "audio.json"), "w") as f:
                json.dump({"language": language, "text": " ".join(texts)}, f)
            run.asr_cmd = cmd
        else:   # ffmpeg 转 WAV
            open(cmd[cmd.index("-ar") + 2], "wb").close()
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return run


def test_识别结果存进缓存_重试直接复用(tmp_path):
    ydl = _FakeYDL({"title": "Opening keynote", "description": "Mistral AI founders Arthur Mensch speak",
                    "upload_date": "20260630", "duration": 60})
    run = _fake_run()
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
            mock.patch.object(local_asr, "_run", side_effect=run):
        got = local_asr.transcribe("vid1", "https://www.youtube.com/watch?v=vid1", str(tmp_path), youtube_dl=ydl)
    assert got["kind"] == "asr" and got["lang"] == "en" and got["upload_date"] == "20260630"
    assert got["dropped_echo_cues"] == 2
    assert run.asr_cmd[run.asr_cmd.index("--model") + 1] == "Qwen/Qwen3-ASR-1.7B"
    assert run.asr_cmd[run.asr_cmd.index("--context") + 1] == "Mistral AI Arthur Mensch"
    assert [t for _, t in pipeline.vtt_to_paragraphs(got["path"])] == ["hello world bye now"]
    meta = json.load(open(tmp_path / "vid1.asr.json"))
    assert meta["model"] == "Qwen/Qwen3-ASR-1.7B" and meta["description"].startswith("Mistral")
    # 临时音频不留在缓存目录
    assert sorted(os.listdir(tmp_path)) == ["vid1.asr.json", "vid1.asr.vtt"]
    # 再来一次：不下载、不识别
    with mock.patch.object(local_asr, "_run", side_effect=AssertionError("不该再跑")):
        again = local_asr.transcribe("vid1", "u", str(tmp_path), youtube_dl=None)
    assert again["path"] == got["path"] and again["kind"] == "asr"


def test_识别不出内容或工具没装_报清楚原因(tmp_path):
    ydl = _FakeYDL({"title": "t", "description": "", "duration": 60})
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
            mock.patch.object(local_asr, "_run", side_effect=_fake_run(texts=("",))):
        with pytest.raises(RuntimeError, match="没有识别出内容"):
            local_asr.transcribe("v2", "u", str(tmp_path), youtube_dl=ydl)
    with mock.patch.object(local_asr, "unavailable_reason", return_value="没有安装 mlx-qwen3-asr"):
        with pytest.raises(RuntimeError, match="mlx-qwen3-asr"):
            local_asr.transcribe("v3", "u", str(tmp_path), youtube_dl=ydl)


def test_停止任务时结束识别子进程():
    with pytest.raises(Stopped):
        local_asr._run(["sleep", "30"], stop_flag=lambda: True, timeout=60)


def test_没有字幕时改用本地识别_其他原因不识别(tmp_path):
    entry = {"id": "abcdefghijk", "title": "Opening keynote"}
    got = {"lang": "en", "path": "p", "description": "", "upload_date": "", "kind": "asr"}
    logs = []
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "transcribe", return_value=got) as tr:
        sub, problem = pipeline.transcribe_without_captions(entry, str(tmp_path),
                                                            report=lambda **kw: logs.append(kw.get("log")))
    assert sub == got and problem == "" and tr.called
    assert "本地语音识别" in logs[0]
    with mock.patch.object(local_asr, "unavailable_reason", return_value="本地语音识别只支持 Apple Silicon 的 Mac"):
        sub, problem = pipeline.transcribe_without_captions(entry, str(tmp_path))
    assert sub is None and "Apple Silicon" in problem


def test_下载音频失败的报错不带终端颜色码(tmp_path):
    def broken(opts):
        raise RuntimeError("\x1b[0;31mERROR:\x1b[0m [youtube] x: This video is unavailable")
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""):
        with pytest.raises(RuntimeError) as ei:
            local_asr.transcribe("v4", "u", str(tmp_path), youtube_dl=broken)
    assert str(ei.value) == "下载音频失败：ERROR: [youtube] x: This video is unavailable"


def test_中文上下文_西文词和中文短句_不要时间轴和长句():
    terms = local_asr.context_terms(
        "151. 17岁被2026年ICML收录论文的小少年：我bet开心！",
        "17岁的高二学生苏庭灏（Jonathan），关于Attention机制的论文刚刚被ICML 2026 Main Track接收。"
        "AI让他和同学们有时会感到失去了一些人生的意义感。\n00:03 开场 04:12 预训练")
    assert "ICML" in terms and "Attention" in terms and "Jonathan" in terms
    assert "岁的高二学生苏庭灏" in terms and "开场" in terms
    assert not any(t.isdigit() for t in terms)                   # 时间轴 00 03 04 12
    assert not any(len(t) > 16 for t in terms)                   # 长句不要


def test_中文念上下文_重复出现才删_主持人照简介念一遍不删():
    terms = ["ICML", "岁的高二学生苏庭灏", "关于机制的论文刚刚被"]
    leak = _cues("岁的高二学生苏庭灏", "关于机制的论文刚刚被")
    intro = _cues("嘉宾是十七岁的高二学生", "岁的高二学生苏庭灏", "关于机制的论文刚刚被", "接收了")
    talk = _cues("我们聊了聊他的研究", "还有他对模型公司的看法")
    # 只出现一次：主持人在念开场白，保留
    kept, dropped = local_asr.drop_context_echo(intro + talk, terms)
    assert dropped == 0
    # 无人讲话处一遍遍重复：删掉
    kept, dropped = local_asr.drop_context_echo(intro + talk + leak + leak, terms)
    assert dropped == 6   # 开场白那一段也在整篇里重复出现了，一并删掉（宁可少一句开场白）
    assert [t for _, t in kept] == ["嘉宾是十七岁的高二学生", "接收了", "我们聊了聊他的研究", "还有他对模型公司的看法"]


def test_中文字幕拼段落不插空格_中西文之间照常空格(tmp_path):
    path = str(tmp_path / "zh.vtt")
    local_asr.write_vtt(path, _cues("把模型做好可以以后应", "用公司也是靠模型", "来挣钱 Codex", "那个CloudCoWork"))
    assert [t for _, t in pipeline.vtt_to_paragraphs(path)] == ["把模型做好可以以后应用公司也是靠模型来挣钱 Codex 那个CloudCoWork"]


def test_整理稿开头写明文字来源():
    base = {"title": "T", "url": "u", "duration": 60}
    def note(**kw):
        md = pipeline.render_speech_md({**base, **kw}, "S", "hello", None, None, content_type="summit")
        return next(l for l in md.splitlines() if l.startswith("- 说明："))
    assert "基于本地语音识别结果整理" in note(sub_kind="asr")
    assert "基于上传者提供的字幕整理" in note(sub_kind="manual")
    assert "基于自动字幕整理" in note()


def test_下载音频中途断开会重下_视频不可用不重试(tmp_path):
    calls = []

    def flaky(opts):
        calls.append(opts)
        if len(calls) == 1:
            raise RuntimeError("\x1b[0;31mERROR:\x1b[0m \r[download] Got error: 125302 bytes read, 9851922 more expected")
        return _FakeYDL({"title": "t", "description": "", "duration": 60})(opts)
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "DOWNLOAD_RETRY_WAIT", 0), \
            mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
            mock.patch.object(local_asr, "_run", side_effect=_fake_run()):
        got = local_asr.transcribe("v5", "u", str(tmp_path / "a"), youtube_dl=flaky)
    assert len(calls) == 2 and got["kind"] == "asr"

    calls.clear()
    def gone(opts):
        calls.append(opts)
        raise RuntimeError("ERROR: [youtube] x: Private video. Sign in if you've been granted access")
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "DOWNLOAD_RETRY_WAIT", 0):
        with pytest.raises(RuntimeError, match="Private video"):
            local_asr.transcribe("v6", "u", str(tmp_path / "b"), youtube_dl=gone)
    assert len(calls) == 1

    calls.clear()
    def always_cut(opts):
        calls.append(opts)
        raise RuntimeError("ERROR: [download] Got error: 1 bytes read, 2 more expected")
    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "DOWNLOAD_RETRY_WAIT", 0):
        with pytest.raises(RuntimeError, match="more expected"):
            local_asr.transcribe("v7", "u", str(tmp_path / "c"), youtube_dl=always_cut)
    assert len(calls) == local_asr.DOWNLOAD_ATTEMPTS


def test_夹着英文术语的中文节目算中文():
    assert local_asr.is_mostly_chinese("我们去年把整个团队的重心从做研究转到真正去部署，发现机器人在客户现场跑起来以后，最难的不是模型本身，而是reliability")
    assert not local_asr.is_mostly_chinese("We compared VLA and world action models, 机器人 matters.")
    assert not local_asr.is_mostly_chinese("")


def test_语言判错失败时_中文标题的按中文再识别一次(tmp_path):
    ok = _fake_run(language="Chinese", texts=("大家好", "今天聊聊展会"))
    cmds = []

    def run(cmd, stop_flag, timeout):
        if "mlx_qwen3_asr" in cmd:
            cmds.append(cmd)
            if "--language" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, "Error: Korean tokenization requires optional dependency", "")
        return ok(cmd, stop_flag, timeout)

    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
            mock.patch.object(local_asr, "_run", side_effect=run):
        got = local_asr.transcribe("v7", "u", str(tmp_path / "a"), title="AI走进物理，中国走向世界｜IFA 2026全景解析",
                                   youtube_dl=_FakeYDL({"title": "t", "description": "", "duration": 60}))
    assert len(cmds) == 2 and cmds[1][-2:] == ["--language", "Chinese"]
    assert got["lang"] == "zh"


def test_英文标题失败不重试(tmp_path):
    cmds = []

    def run(cmd, stop_flag, timeout):
        if "mlx_qwen3_asr" in cmd:
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "Error: boom", "")
        return _fake_run()(cmd, stop_flag, timeout)

    with mock.patch.object(local_asr, "unavailable_reason", return_value=""), \
            mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
            mock.patch.object(local_asr, "_run", side_effect=run):
        with pytest.raises(RuntimeError, match="语音识别失败"):
            local_asr.transcribe("v8", "u", str(tmp_path / "a"), title="Opening keynote",
                                 youtube_dl=_FakeYDL({"title": "t", "description": "", "duration": 60}))
    assert len(cmds) == 1


def test_标题末尾的话题标签去掉():
    s = pipeline.strip_title_hashtags
    assert s("媒体最大的问题｜钦文对话马兆远 #socialmedia  #ai  #anxiety  #podcast  #interview") == "媒体最大的问题｜钦文对话马兆远"
    assert s("德国IFA，51%展区被中国企业“占领” #ai #podcast #economy") == "德国IFA，51%展区被中国企业“占领”"
    assert s("Lex Fridman Podcast #452") == "Lex Fridman Podcast #452"       # 期数不是标签
    assert s("学C#语言") == "学C#语言" and s("Why I use C#") == "Why I use C#"
    assert s("#ai #podcast") == "#ai #podcast"                               # 整个标题都是标签：不动


class _ListingDL:
    """模拟 pipeline._youtube_dl：只回视频信息，字幕列表是空的。"""
    def __init__(self, info):
        self.info = info

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        return dict(self.info)


@pytest.mark.parametrize("duration,days_ago,expected", [
    (26, 1, "no_subtitles"),        # 刚上传的短视频：不等字幕
    (180, 1, "no_subtitles"),
    (181, 1, "captions_pending"),   # 长视频照旧等
    (0, 1, "captions_pending"),     # 时长不知道：照旧等
    (3600, 30, "no_subtitles"),     # 过了等的天数：照旧算没有字幕
])
def test_recent_short_video_without_captions_is_not_pending(tmp_path, monkeypatch, duration, days_ago, expected):
    from datetime import datetime, timedelta
    day = (datetime.now().date() - timedelta(days=days_ago)).strftime("%Y%m%d")
    info = {"id": "abcdefghijk", "title": "T", "upload_date": day, "duration": duration, "subtitles": {}, "automatic_captions": {}}
    monkeypatch.setattr(pipeline, "_youtube_dl", lambda opts: _ListingDL(info))
    monkeypatch.setattr(pipeline, "SUBTITLE_RELIST_WAIT", 0)
    monkeypatch.setattr(pipeline, "youtube_cookies_active", lambda: False)
    status = {}
    assert pipeline.download_subtitle("abcdefghijk", str(tmp_path), ["en"], status=status) is None
    assert status["reason"] == expected


def test_silent_short_video_is_not_listed_again(monkeypatch):
    """短视频没有字幕也没有人声：处理记录里记了 no_content，检查新单集时不再列出；普通的失败照旧列出、能重试。"""
    from apps.summit2md import tracking
    rows = {"silent": {"ok": False, "no_content": True, "error": "这个短视频没有字幕，也没有识别出人声；不会再列出来"},
            "failed": {"ok": False, "error": "网络出错"},
            "done": {"ok": True, "error": None}}
    monkeypatch.setattr(tracking, "_manifest_entries", lambda folder: rows)
    monkeypatch.setattr(tracking, "_queued_ids", lambda folder: [])
    entries = [{"id": i, "title": i, "url": f"https://www.youtube.com/watch?v={i}", "duration": 20} for i in ("silent", "failed", "done", "fresh")]
    new = tracking.find_new({"folder": "/x", "kind": "podcast", "url": "https://www.youtube.com/@x"}, entries)
    assert [e["id"] for e in new if e["id"] != "fresh"] == ["failed"] and "fresh" in [e["id"] for e in new]
