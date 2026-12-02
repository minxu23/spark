"""云端第 1 步第 3 批：模型、转写、cookie 的配置能由调用方显式传入（docs/云端第1步方案.md 第 4 节、第 10 节第 3 批）。

两类测试：
- 不传新参数：current_config()、youtube_cookie_opts()、gate_key() 跟以前一样；个人版音频外发默认关。
- 传了完整配置：全局设置、钥匙文件、钥匙的环境变量都没被读（4.3 节的替身：一调就抛错）。
另有：报错文字和日志里搜不到钥匙的值。

不连网、不连真实 Ollama、不碰 ~/.spark 和真实笔记库：请求全换成假的打开器或假的 urlopen。
"""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import time
import urllib.error
from unittest import mock

import pytest

from apps.summit import asr_backends, local_asr, pipeline, transcribe_batch
from core import keys as core_keys
from core import llm as core_llm
from core import llm_gate
from core import paths as core_paths
from core import settings as core_settings
from core import vault as core_vault

CFG_KEY = "cfg-key-7f3a9c1e5b2d"            # 调用方给的钥匙（假的）
ENV_KEYS = {                                 # 环境变量里的钥匙（假的）：传了配置时一个都不能用上
    "SPARK_ASR_API_KEY": "env-asr-key-11aa22bb",
    "SPARK_ASR_SERVER_API_KEY": "env-asr-server-key-33cc44dd",
    "OPENROUTER_API_KEY": "env-openrouter-key-55ee66ff",
}
CLOUD_ASR = asr_backends.ASRConfig(backend="asr_server", api_base="https://asr.example.test", model="",
                                   api_key=CFG_KEY, allow_cloud_upload=True)
VIDEO_ID = "abcdefghijk"


# ---------------------------------------------------------------- 4.3 节的替身

class GlobalRead(AssertionError):
    pass


def _forbidden(name):
    def stub(*a, **k):
        raise GlobalRead(f"传了完整配置，却读了全局：{name}")
    return stub


@pytest.fixture
def env_keys(monkeypatch):
    for k, v in ENV_KEYS.items():
        monkeypatch.setenv(k, v)
    return ENV_KEYS


@pytest.fixture
def no_globals(monkeypatch, env_keys):
    """把 4.3 节列的全局读取（再加几处同类的）换成一调就抛错的替身；环境变量里放着假钥匙。"""
    targets = [
        (core_paths, "spark_home"), (core_paths, "resolve"),
        (core_settings, "load"), (core_settings, "get"), (core_settings, "settings_path"),
        (core_settings, "load_with_status"), (core_settings, "youtube_cookies_file"),
        (core_settings, "youtube_cookies_path"),
        (core_vault, "vault_root"),
        (core_keys, "resolve"), (core_keys, "read_key_file"), (core_keys, "key_file_path"),
        (core_keys, "display_dir"), (core_keys, "source_of"),
        (llm_gate, "ollama_address"), (llm_gate, "default_target"),
    ]
    try:
        from core import subscriptions_store
        targets.append((subscriptions_store, "store_path"))
    except ImportError:  # pragma: no cover
        pass
    for mod, name in targets:
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, _forbidden(f"{mod.__name__}.{name}"))
    return env_keys


@pytest.fixture
def no_real_keys(tmp_path, monkeypatch):
    """不传参的老路径会去找钥匙文件：指到空的临时目录，不读真的 ~/.spark/keys；钥匙的环境变量清空。"""
    empty = tmp_path / "keys"
    empty.mkdir()
    monkeypatch.setattr(core_keys, "SEARCH_DIRS", (str(empty),))
    monkeypatch.setattr(core_keys, "SPARK_KEYS_DIR", str(empty))
    for name in core_keys.ENV_VARS.values():
        monkeypatch.delenv(name, raising=False)
    return empty


# ---------------------------------------------------------------- 假的识别服务

class _Resp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeASRServer:
    """换掉 asr_backends._NO_REDIRECT_OPENER：记下每个请求的地址和请求头，回识别服务的 JSON。"""
    def __init__(self, fail_with=None):
        self.requests = []
        self.fail_with = fail_with

    def open(self, req, timeout=None):
        self.requests.append((req.full_url, dict(req.header_items())))
        if self.fail_with is not None:
            raise self.fail_with
        if req.full_url.endswith("/transcribe"):
            return _Resp({"job_id": "j1"})
        if "/jobs/" in req.full_url:
            return _Resp({"status": "completed", "result": {"language": "English", "text": "hello world"}})
        if req.full_url.endswith("/health"):
            return _Resp({"model": "fake-asr"})
        raise AssertionError(f"没想到的请求：{req.full_url}")


def _fake_run(cmd, stop_flag, timeout):
    """ffmpeg 转 WAV：只建一个空文件。"""
    open(cmd[cmd.index("-ar") + 2], "wb").close()
    return subprocess.CompletedProcess(cmd, 0, "", "")


def _fake_download(url, tmp, youtube_dl, stop_flag):
    youtube_dl({"probe": True})          # 走一遍调用方给的 youtube_dl，好检查登录状态来源
    with open(os.path.join(tmp, "audio.m4a"), "wb") as f:
        f.write(b"audio")
    return {"title": "Talk", "description": "", "upload_date": "20261201", "duration": 60}


class _RecordingYDL:
    """换掉 pipeline._youtube_dl：记下每次收到的 cookies 参数。签名跟改之前一样只收 opts 时也能用。"""
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, opts, **kw):
        self.calls.append(kw)
        rec = self

        class _Ctx:
            def __enter__(self_inner):
                class _Y:
                    def extract_info(self_y, url, download=False):
                        if rec.error:
                            raise RuntimeError(rec.error)
                        return {}
                return _Y()

            def __exit__(self_inner, *a):
                return False
        return _Ctx()


def _secrets():
    return [CFG_KEY, *ENV_KEYS.values()]


def _assert_no_secret(text):
    for s in _secrets():
        assert s not in (text or ""), "钥匙进了报错或日志"


# ================================================================ 闸门 core/llm_gate

class TestGateKey:
    CASES = [
        ("ollama", ""), ("ollama", "http://192.168.1.9:11434/"),
        ("openai_compatible", "http://localhost:11434/v1"), ("openrouter", "http://127.0.0.1:11434/v1"),
        ("openai_compatible", "http://192.168.1.88:11434/v1"), ("openai_compatible", "https://api.openai.com/v1"),
        ("openrouter", "https://openrouter.ai/api/v1"), ("openrouter", ""), ("cli", "http://127.0.0.1:11434"),
    ]

    @pytest.mark.parametrize("saved", ["", "http://192.168.1.88:11434"])
    def test_不传新参数_结果跟以前一样(self, saved):
        core_settings.save({"ai": {"api_bases": {"ollama": saved}}})
        expected = {
            ("ollama", ""): "http://127.0.0.1:11434",
            ("ollama", "http://192.168.1.9:11434/"): "http://192.168.1.9:11434",
            ("openai_compatible", "http://localhost:11434/v1"): None if saved else "http://127.0.0.1:11434",
            ("openrouter", "http://127.0.0.1:11434/v1"): None if saved else "http://127.0.0.1:11434",
            ("openai_compatible", "http://192.168.1.88:11434/v1"): "http://192.168.1.88:11434" if saved else None,
        }
        for backend, base in self.CASES:
            got = llm_gate.gate_key(backend, base)
            assert got == expected.get((backend, base)), (backend, base)
            assert llm_gate.gate_key(backend, base, ollama_base=None) == got

    def test_OpenRouter官方地址_不读设置(self, no_globals):
        assert llm_gate.gate_key("openrouter", "https://openrouter.ai/api/v1") is None
        assert llm_gate.gate_key("openrouter", "https://openrouter.ai/api/v1/") is None
        assert llm_gate.gate_key("openrouter", "") is None
        with llm_gate.hold_for("openrouter", "https://openrouter.ai/api/v1"):
            pass
        assert llm_gate.try_hold_for("openrouter", "https://openrouter.ai/api/v1") is not None

    def test_调用方给Ollama地址_只拿它比_不读设置(self, no_globals):
        ollama = "http://10.1.2.3:11434"
        assert llm_gate.gate_key("openai_compatible", "http://10.1.2.3:11434/v1", ollama_base=ollama) == ollama
        assert llm_gate.gate_key("openai_compatible", "http://127.0.0.1:11434/v1", ollama_base=ollama) is None
        # 空串：没有 Ollama 地址，兼容后端一律不过闸门；后端本身是 ollama 时照旧过
        assert llm_gate.gate_key("openai_compatible", "http://127.0.0.1:11434/v1", ollama_base="") is None
        assert llm_gate.gate_key("ollama", "", ollama_base="") == "http://127.0.0.1:11434"
        with llm_gate.hold_for("openai_compatible", "https://api.example.test/v1", ollama_base=""):
            pass
        with llm_gate.request("openai_compatible", "https://api.example.test/v1", ollama_base=""):
            pass

    def test_模型调用走OpenRouter官方地址_钥匙用传入的_不读全局(self, no_globals, monkeypatch):
        seen = []

        def fake_urlopen(req, timeout=None, context=None):
            seen.append(dict(req.header_items()))
            return _Resp({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
        monkeypatch.setattr(core_llm.urllib.request, "urlopen", fake_urlopen)
        text = core_llm.complete("hi", "openrouter", api_key=CFG_KEY, model="m/x",
                                 api_base=core_llm.OPENROUTER_API_BASE)
        assert text == "ok"
        assert seen and all(h.get("Authorization") == f"Bearer {CFG_KEY}" for h in seen)


# ================================================================ cookie：pipeline.youtube_cookie_opts 等

class TestCookieSource:
    def test_不传参数_跟以前一样按设置走(self, monkeypatch):
        monkeypatch.setattr(core_settings, "youtube_cookies_file", lambda: ("/x/cookies.txt", ""))
        assert pipeline.youtube_cookie_opts() == {"cookiefile": "/x/cookies.txt"}
        assert pipeline.youtube_cookie_opts(None) == {"cookiefile": "/x/cookies.txt"}
        monkeypatch.setattr(core_settings, "youtube_cookies_file", lambda: ("", ""))
        monkeypatch.setattr(core_settings, "get", lambda key: "")
        assert pipeline.youtube_cookie_opts() == {}
        monkeypatch.setattr(core_settings, "get", lambda key: "firefox" if key == "youtube.cookies_browser" else "")
        monkeypatch.setattr(pipeline, "youtube_cookie_problem", lambda b: "")
        assert pipeline.youtube_cookie_opts() == {"cookiesfrombrowser": ("firefox",)}

    def test_传了来源_只按它来_不读设置(self, no_globals, monkeypatch):
        assert pipeline.youtube_cookie_opts(pipeline.NO_COOKIES) == {}
        assert pipeline.youtube_cookie_opts(pipeline.CookieSource(file="/c/cookies.txt")) == {
            "cookiefile": "/c/cookies.txt"}
        monkeypatch.setattr(pipeline, "youtube_cookie_problem", lambda b: "")
        assert pipeline.youtube_cookie_opts(pipeline.CookieSource(browser="firefox")) == {
            "cookiesfrombrowser": ("firefox",)}
        monkeypatch.setattr(pipeline, "youtube_cookie_problem", lambda b: "读不到")
        assert pipeline.youtube_cookie_opts(pipeline.CookieSource(browser="firefox")) == {}

    def test_被要求验证不是机器人时_不用登录状态也不读设置(self, no_globals, monkeypatch):
        seen = []

        class FakeYDL:
            def __init__(self, opts):
                seen.append(opts)

            def __enter__(self):
                raise RuntimeError("Sign in to confirm you're not a bot")

            def __exit__(self, *a):
                return False
        monkeypatch.setattr(pipeline.yt_dlp, "YoutubeDL", FakeYDL)
        monkeypatch.setattr(pipeline, "_yt_cookies_until", [time.monotonic() + 100])   # 登录状态正在借用期
        monkeypatch.setattr(pipeline, "_yt_cooldown_until", [0.0])
        monkeypatch.setattr(pipeline, "_yt_rate_limit_streak", [0])
        monkeypatch.setattr(pipeline, "_yt_last_finish", [0.0])
        with pytest.raises(RuntimeError):
            with pipeline._youtube_dl({"quiet": True}, cookies=pipeline.NO_COOKIES):
                pass
        assert seen and not any(k in seen[0] for k in ("cookiefile", "cookiesfrombrowser"))

    def test_下载字幕_每次访问YouTube都带上来源(self, no_globals, tmp_path, monkeypatch):
        rec = _RecordingYDL(error="Sign in to confirm you're not a bot")
        monkeypatch.setattr(pipeline, "_youtube_dl", rec)
        status = {}
        assert pipeline.download_subtitle(VIDEO_ID, str(tmp_path), ["en"], status=status,
                                          cookies=pipeline.NO_COOKIES) is None
        assert status["reason"] == "bot_check"
        assert rec.calls and all(c == {"cookies": pipeline.NO_COOKIES} for c in rec.calls)

    def test_下载字幕_不传来源时调用跟以前一样(self, tmp_path, monkeypatch):
        calls = []

        def old_style(opts):          # 改之前的签名：只收 opts
            calls.append(opts)
            return _RecordingYDL(error="Sign in to confirm you're not a bot")(opts)
        monkeypatch.setattr(pipeline, "_youtube_dl", old_style)
        assert pipeline.download_subtitle(VIDEO_ID, str(tmp_path), ["en"], status={}) is None
        assert calls

    def test_列节目_来源传给YouTube列表(self, no_globals, monkeypatch):
        got = []
        monkeypatch.setattr(pipeline, "_fetch_youtube_playlist",
                            lambda url, **kw: got.append(kw) or {"entries": []})
        pipeline.fetch_playlist("https://www.youtube.com/@someone", recent=3, cookies=pipeline.NO_COOKIES)
        assert got == [{"recent": 3, "cookies": pipeline.NO_COOKIES}]
        got.clear()
        pipeline.fetch_playlist("https://www.youtube.com/@someone", recent=3)
        assert got == [{"recent": 3}]

    def test_列节目到猜类型抽样_每次访问YouTube都带上来源(self, no_globals, monkeypatch):
        calls = []
        listing = {"id": "PLx", "title": "Some videos", "channel_id": "UCabc",
                   "entries": [{"id": "aaaaaaaaaaa", "title": "One"}, {"id": "bbbbbbbbbbb", "title": "Two"}]}

        def fake(opts, **kw):
            calls.append(kw)

            class _Ctx:
                def __enter__(self_inner):
                    class _Y:
                        def extract_info(self_y, url, download=False):
                            return dict(listing) if "list=" in url else {"upload_date": "20260101"}
                    return _Y()

                def __exit__(self_inner, *a):
                    return False
            return _Ctx()
        monkeypatch.setattr(pipeline, "_youtube_dl", fake)
        pipeline.fetch_playlist("https://www.youtube.com/playlist?list=PLx", cookies=pipeline.NO_COOKIES)
        assert len(calls) >= 3          # 列表一次，抽样首尾各一次
        assert all(c == {"cookies": pipeline.NO_COOKIES} for c in calls)


# ================================================================ 语音识别：asr_backends / local_asr / pipeline

class TestASRDefaults:
    def test_个人版音频外发默认关(self, no_real_keys):
        assert core_settings.load()["asr"].get("allow_cloud_upload") is False
        assert asr_backends.current_config().allow_cloud_upload is False
        assert asr_backends.ASRConfig(backend="openai_audio", api_base="https://x", model="m",
                                      api_key="k").allow_cloud_upload is False
        core_settings.save({"asr": {"backend": "openai_audio", "api_base": "https://asr.example.test/v1",
                                    "model": "whisper"}})
        cfg = asr_backends.current_config()
        assert cfg.allow_cloud_upload is False
        assert "音频外发默认关闭" in asr_backends.unavailable_reason(cfg, ffmpeg="ffmpeg")
        with pytest.raises(RuntimeError, match="音频外发默认关闭"):
            asr_backends._enforce_upload_policy(cfg)

    def test_不传配置_跟以前一样从设置和钥匙读(self, no_real_keys, monkeypatch):
        core_settings.save({"asr": {"backend": "asr_server", "api_base": "", "model": "ignored"}})
        monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "server-key-from-env")
        cfg = asr_backends.current_config()
        assert cfg == asr_backends.ASRConfig(backend="asr_server", api_base=core_settings.DEFAULT_ASR_SERVER_BASE,
                                             model="ignored", api_key="server-key-from-env",
                                             allow_cloud_upload=False)
        assert local_asr.active_source() == local_asr.active_source(None) == ("用语音识别服务识别", "未注明模型")
        assert local_asr.active_label() == asr_backends.label(None) == asr_backends.NO_MODEL_TEXT


class TestASRExplicit:
    def test_识别_传了配置只用它_不读设置和钥匙(self, no_globals, tmp_path, monkeypatch):
        server = _FakeASRServer()
        ydl = _RecordingYDL()
        monkeypatch.setattr(asr_backends, "_NO_REDIRECT_OPENER", server)
        monkeypatch.setattr(local_asr, "ffmpeg_path", lambda: "ffmpeg")
        monkeypatch.setattr(local_asr, "_run", _fake_run)
        monkeypatch.setattr(local_asr, "_download_audio", _fake_download)
        got = local_asr.transcribe(VIDEO_ID, f"https://www.youtube.com/watch?v={VIDEO_ID}", str(tmp_path),
                                   youtube_dl=ydl, asr_config=CLOUD_ASR)
        assert got["kind"] == "asr" and got["asr_backend"] == "asr_server"
        assert [u for u, _ in server.requests][:2] == ["https://asr.example.test/transcribe",
                                                      "https://asr.example.test/jobs/j1"]
        for _url, headers in server.requests:
            assert headers.get("Authorization") == f"Bearer {CFG_KEY}"
        assert local_asr.active_source(CLOUD_ASR) == ("用语音识别服务识别", "未注明模型")
        assert local_asr.active_label(CLOUD_ASR) == asr_backends.NO_MODEL_TEXT
        assert local_asr.unavailable_reason(CLOUD_ASR) == ""

    def test_没字幕改用识别_配置和登录状态都往下传(self, no_globals, tmp_path, monkeypatch):
        seen = {}
        rec = _RecordingYDL()
        monkeypatch.setattr(pipeline, "_youtube_dl", rec)
        monkeypatch.setattr(local_asr, "ffmpeg_path", lambda: "ffmpeg")

        def fake_transcribe(video_id, url, cache_dir, *, youtube_dl, title="", stop_flag=None, asr_config=None):
            seen["asr_config"] = asr_config
            with youtube_dl({"probe": True}):
                pass
            return {"kind": "asr", "lang": "en", "path": "x", "description": ""}
        monkeypatch.setattr(local_asr, "transcribe", fake_transcribe)
        logs = []
        got, problem = pipeline.transcribe_without_captions(
            {"id": VIDEO_ID, "title": "Talk"}, str(tmp_path), report=lambda **kw: logs.append(kw.get("log", "")),
            asr_config=CLOUD_ASR, cookies=pipeline.NO_COOKIES)
        assert problem == "" and got["kind"] == "asr"
        assert seen["asr_config"] is CLOUD_ASR
        assert rec.calls == [{"cookies": pipeline.NO_COOKIES}]
        assert logs and all(CFG_KEY not in line for line in logs)

    def test_处理任务_配置和登录状态传到取字幕和识别(self, tmp_path):
        short = tmp_path / "s.vtt"
        short.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:00.900\nwords\n", encoding="utf-8")
        sub = {"lang": "en", "path": str(short), "description": "", "upload_date": "", "kind": "auto"}
        entry = {"id": "vid12345678", "title": "Long Talk", "url": "https://www.youtube.com/watch?v=vid12345678",
                 "duration": 3600, "index": 1, "is_raw_session": False}
        common = dict(summit_title="Cfg", source_url="https://www.youtube.com/playlist?list=t",
                      output_base_dir=str(tmp_path), backend="cli", api_key="", model="",
                      lang_prefs=["en"], do_summary=False, progress_cb=lambda kw: None, allow_asr=True)
        with mock.patch.object(pipeline, "download_subtitle", return_value=sub) as dl, \
             mock.patch.object(pipeline, "transcribe_without_captions", return_value=(None, "识别没成")) as asr:
            pipeline.process_job(entries=[dict(entry)], asr_config=CLOUD_ASR, cookies=pipeline.NO_COOKIES, **common)
        assert dl.call_args.kwargs["cookies"] is pipeline.NO_COOKIES
        assert asr.call_args.kwargs["asr_config"] is CLOUD_ASR
        assert asr.call_args.kwargs["cookies"] is pipeline.NO_COOKIES
        # 不传：调用里没有这两个参数，跟以前一模一样
        with mock.patch.object(pipeline, "download_subtitle", return_value=sub) as dl, \
             mock.patch.object(pipeline, "transcribe_without_captions", return_value=(None, "识别没成")) as asr:
            pipeline.process_job(entries=[dict(entry, id="vid87654321")], **common)
        assert "cookies" not in dl.call_args.kwargs
        assert "asr_config" not in asr.call_args.kwargs and "cookies" not in asr.call_args.kwargs


class TestTranscribeBatch:
    def _item(self, tmp_path, kind):
        folder = tmp_path / kind
        folder.mkdir()
        return {"folder": str(folder), "kind": kind, "rows": {"e1": {"entry": {"title": "t"}}}}

    def test_传了配置_交给识别检查和处理任务(self, tmp_path, monkeypatch):
        reasons, jobs = [], []
        monkeypatch.setattr(local_asr, "unavailable_reason", lambda cfg=None: reasons.append(cfg) or "")
        monkeypatch.setattr(pipeline, "process_job", lambda **kw: jobs.append(kw) or {"rows": []})
        llm = {"backend": "openrouter", "api_key": CFG_KEY, "model": "m/x", "api_base": core_llm.OPENROUTER_API_BASE}
        transcribe_batch.run([self._item(tmp_path, "podcast")], llm=llm, asr_config=CLOUD_ASR,
                             cookies=pipeline.NO_COOKIES)
        assert reasons == [CLOUD_ASR]
        assert jobs and jobs[0]["asr_config"] is CLOUD_ASR and jobs[0]["cookies"] is pipeline.NO_COOKIES
        reasons.clear()
        jobs.clear()
        transcribe_batch.run([self._item(tmp_path, "summit")], llm=llm)
        assert reasons == [None]
        assert jobs and "asr_config" not in jobs[0] and "cookies" not in jobs[0]

    def test_信息跟进文件夹接不了传入的配置_整批不开始(self, tmp_path, monkeypatch):
        monkeypatch.setattr(local_asr, "unavailable_reason", lambda cfg=None: pytest.fail("不该开始"))
        with pytest.raises(ValueError):
            transcribe_batch.run([self._item(tmp_path, "track")], llm={"backend": "cli"}, asr_config=CLOUD_ASR)


# ================================================================ 钥匙不进报错和日志

class TestNoKeyInErrorsOrLogs:
    def test_识别配置的repr里没有钥匙(self):
        _assert_no_secret(repr(CLOUD_ASR))
        _assert_no_secret(str(CLOUD_ASR))

    @pytest.mark.parametrize("error", [
        urllib.error.HTTPError("https://asr.example.test/transcribe", 401, "Unauthorized", {},
                               io.BytesIO(b'{"error":"bad token"}')),
        urllib.error.URLError("connection refused"),
    ])
    def test_识别失败的报错和日志里没有钥匙(self, error, no_globals, tmp_path, monkeypatch, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        monkeypatch.setattr(asr_backends, "_NO_REDIRECT_OPENER", _FakeASRServer(fail_with=error))
        monkeypatch.setattr(asr_backends, "_sleep_check", lambda *a, **k: None)
        monkeypatch.setattr(pipeline, "_youtube_dl", _RecordingYDL())
        monkeypatch.setattr(local_asr, "ffmpeg_path", lambda: "ffmpeg")
        monkeypatch.setattr(local_asr, "_run", _fake_run)
        monkeypatch.setattr(local_asr, "_download_audio", _fake_download)
        logs = []
        got, problem = pipeline.transcribe_without_captions(
            {"id": VIDEO_ID, "title": "Talk"}, str(tmp_path), report=lambda **kw: logs.append(kw.get("log", "")),
            asr_config=CLOUD_ASR, cookies=pipeline.NO_COOKIES)
        assert got is None and problem
        out = capsys.readouterr()
        for text in [problem, *logs, out.out, out.err, caplog.text]:
            _assert_no_secret(text)

    def test_模型调用失败的报错里没有钥匙(self, no_globals, monkeypatch):
        def fake_urlopen(req, timeout=None, context=None):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"no auth"}'))
        monkeypatch.setattr(core_llm.urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(core_llm.LLMError) as e:
            core_llm.complete("hi", "openrouter", api_key=CFG_KEY, model="m/x", api_base=core_llm.OPENROUTER_API_BASE)
        _assert_no_secret(str(e.value))
        with pytest.raises(core_llm.LLMError) as e:
            core_llm.complete("hi", "openrouter", api_key=CFG_KEY + "\nX", model="m/x")
        _assert_no_secret(str(e.value))


# ================================================================ 替身本身管用（反证）

class TestStubsBite:
    def test_不传配置的老路径会撞上替身(self, no_globals):
        with pytest.raises(GlobalRead):
            asr_backends.current_config()
        with pytest.raises(GlobalRead):
            local_asr.active_source()
        with pytest.raises(GlobalRead):
            pipeline.youtube_cookie_opts()
        with pytest.raises(GlobalRead):
            llm_gate.gate_key("openai_compatible", "http://10.1.2.3:11434/v1")

    def test_被拦时不传来源会去读设置(self, no_globals, monkeypatch):
        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                raise RuntimeError("Sign in to confirm you're not a bot")

            def __exit__(self, *a):
                return False
        monkeypatch.setattr(pipeline.yt_dlp, "YoutubeDL", FakeYDL)
        monkeypatch.setattr(pipeline, "_yt_cookies_until", [0.0])
        monkeypatch.setattr(pipeline, "_yt_cooldown_until", [0.0])
        monkeypatch.setattr(pipeline, "_yt_rate_limit_streak", [0])
        monkeypatch.setattr(pipeline, "_yt_last_finish", [0.0])
        with pytest.raises(GlobalRead):
            with pipeline._youtube_dl({"quiet": True}):
                pass
