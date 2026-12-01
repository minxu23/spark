"""T1、T3：语音识别改走 API（Qwen3-ASR 识别服务与通用 /v1/audio/transcriptions）验收测试。

全部使用 127.0.0.1 本地假 HTTP 服务，不启动真实识别服务、不联网、不碰真实设置。
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import threading
import urllib.error
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import pytest

from apps.summit2md import asr_backends, local_asr, pipeline
from core import settings as core_settings
from core.llm import Stopped


@pytest.fixture(autouse=True)
def _fast_asr_timings(monkeypatch):
    monkeypatch.setattr(asr_backends, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(asr_backends, "RETRY_BACKOFF", (0.01, 0.01, 0.01))


def _make_fake_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _write_silence_wav(path: str, seconds: float = 1.0, rate: int = 16000) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))


class _FakeYDL:
    def __init__(self, info):
        self.info = info

    def __call__(self, opts):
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


def _fake_ffmpeg_run(wav_seconds: float = 2.0):
    def run(cmd, stop_flag, timeout):
        out = cmd[cmd.index("-ar") + 2]
        _write_silence_wav(out, seconds=wav_seconds)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return run


class TestASRSettingsAndCloudGuard:
    def test_defaults_not_configured_and_cloud_upload_disabled(self):
        cfg = asr_backends.current_config()
        assert cfg.backend == ""
        assert cfg.allow_cloud_upload is False
        # 没选识别服务：识别不可用，原因说清楚；设置页给出怎么配的提示
        assert asr_backends.unavailable_reason(cfg, ffmpeg="ffmpeg") == asr_backends.NOT_CONFIGURED
        assert local_asr.unavailable_reason() == asr_backends.NOT_CONFIGURED
        field = core_settings.describe()["fields"]["asr.backend"]
        assert field["value"] == "" and field["hint"] == core_settings.ASR_NOT_CONFIGURED_HINT
        assert [b["key"] for b in core_settings.describe()["asr_backends"]] == ["asr_server", "openai_audio"]

    def test_legacy_local_value_in_saved_file_is_treated_as_not_configured(self):
        """T3 之前存下的 asr.backend = local_cli：读出来按「没配置」处理，不崩；设置页提示条说明原因。"""
        path = core_settings.settings_path()
        real_spark = os.path.realpath(os.path.expanduser("~/.spark"))
        assert not os.path.realpath(path).startswith(real_spark + os.sep)   # 只写测试用的临时设置文件
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": core_settings.CURRENT_VERSION,
                       "asr": {"backend": "local_cli", "api_base": "", "allow_cloud_upload": False}}, f)
        assert core_settings.load()["asr"]["backend"] == ""
        cfg = asr_backends.current_config()
        assert cfg.backend == "" and cfg.api_key == ""
        assert local_asr.unavailable_reason() == asr_backends.NOT_CONFIGURED
        desc = core_settings.describe()
        assert any(core_settings.LEGACY_LOCAL_ASR_NOTE in n for n in desc["notes"])
        assert desc["fields"]["asr.backend"]["hint"] == core_settings.ASR_NOT_CONFIGURED_HINT
        # 不能再存这个值；存别的设置时这一项写回成空
        with pytest.raises(core_settings.SettingsError):
            core_settings.save({"asr": {"backend": "local_cli"}})
        core_settings.save({"asr": {"auto_transcribe": False}})
        with open(path, encoding="utf-8") as f:
            assert json.load(f)["asr"]["backend"] == ""

    def test_settings_save_and_validate_asr_section(self):
        core_settings.save({
            "asr": {
                "backend": "openai_audio",
                "api_base": "https://api.groq.com/openai/v1",
                "model": "whisper-large-v3-turbo",
                "allow_cloud_upload": False,
            }
        })
        desc = core_settings.describe()
        assert desc["settings"]["asr"]["backend"] == "openai_audio"
        assert desc["settings"]["asr"]["allow_cloud_upload"] is False
        assert any(b["key"] == "asr_server" for b in desc["asr_backends"])
        assert "asr_server" in desc["asr_keys"] and "openai_audio" in desc["asr_keys"]

    def test_cloud_upload_blocked_by_default_for_remote_url(self, monkeypatch):
        monkeypatch.setenv("SPARK_ASR_API_KEY", "test-key")
        core_settings.save({
            "asr": {
                "backend": "openai_audio",
                "api_base": "https://api.groq.com/openai/v1",
                "model": "whisper-large-v3-turbo",
                "allow_cloud_upload": False,
            }
        })
        reason = asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg")
        assert "音频外发默认关闭" in reason
        assert "api.groq.com" in reason

        # 开启音频外发后放行
        core_settings.save({
            "asr": {
                "backend": "openai_audio",
                "api_base": "https://api.groq.com/openai/v1",
                "model": "whisper-large-v3-turbo",
                "allow_cloud_upload": True,
            }
        })
        assert asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg") == ""

    def test_local_asr_server_does_not_require_cloud_upload_toggle(self, monkeypatch):
        monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "local-key")
        core_settings.save({"asr": {"backend": "asr_server", "api_base": "http://127.0.0.1:8765"}})
        assert asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg") == ""

    def test_remote_asr_server_requires_cloud_upload_toggle(self, monkeypatch):
        monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "remote-key")
        core_settings.save({
            "asr": {
                "backend": "asr_server",
                "api_base": "http://192.168.1.50:8765",
                "allow_cloud_upload": False,
            }
        })
        reason = asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg")
        assert "音频外发" in reason and "192.168.1.50:8765" in reason
        core_settings.save({
            "asr": {
                "backend": "asr_server",
                "api_base": "http://192.168.1.50:8765",
                "allow_cloud_upload": True,
            }
        })
        assert asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg") == ""


class TestASRServerBackend:
    def test_async_submit_poll_punctuate_and_cache(self, tmp_path, monkeypatch):
        state = {"polls": 0, "auth": None, "body": b""}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                state["body"] = self.rfile.read(length)
                state["auth"] = self.headers.get("Authorization")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"job_id": "j_123", "status": "queued"}).encode())

            def do_GET(self):
                state["polls"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if state["polls"] == 1:
                    payload = {"job_id": "j_123", "status": "processing"}
                else:
                    payload = {
                        "job_id": "j_123",
                        "status": "completed",
                        "result": {
                            "language": "English",
                            "text": "Hello, world! Welcome to Mistral.",
                            "segments": [
                                {"text": "Hello", "start": 0.0, "end": 0.4},
                                {"text": "world", "start": 0.4, "end": 0.9},
                                {"text": "Welcome", "start": 2.0, "end": 2.5},
                                {"text": "to", "start": 2.5, "end": 2.7},
                                {"text": "Mistral", "start": 2.7, "end": 3.2},
                            ],
                        },
                    }
                self.wfile.write(json.dumps(payload).encode())

        srv, base = _make_fake_server(Handler)
        try:
            monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "secret-server-key")
            core_settings.save({"asr": {"backend": "asr_server", "api_base": base}})
            ydl = _FakeYDL({"title": "Opening keynote", "description": "Mistral AI", "duration": 10})
            with mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
                    mock.patch.object(local_asr, "_run", side_effect=_fake_ffmpeg_run()):
                got = local_asr.transcribe("srv1", "https://youtu.be/srv1", str(tmp_path), youtube_dl=ydl)
        finally:
            srv.shutdown()

        assert state["auth"] == "Bearer secret-server-key"
        assert b'name="timestamps"' in state["body"] and b"true" in state["body"]
        assert b'name="context"' in state["body"]
        assert got["kind"] == "asr" and got["lang"] == "en"
        cues = local_asr.parse_vtt(open(got["path"], encoding="utf-8").read())
        assert len(cues) == 2
        assert cues[0][1] == "Hello, world!"
        assert cues[1][1] == "Welcome to Mistral."
        meta = json.load(open(tmp_path / "srv1.asr.json", encoding="utf-8"))
        assert meta["backend"] == "asr_server"
        assert meta["model"].startswith("asr_server:")

    def test_chinese_title_retries_with_chinese_language_and_503_backoff(self, tmp_path, monkeypatch):
        calls = {"post": 0, "langs": []}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                calls["post"] += 1
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                # 第一次模拟 503 瞬断，验证退避重试
                if calls["post"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"busy")
                    return
                has_zh = b"Chinese" in raw
                calls["langs"].append("Chinese" if has_zh else None)
                self.send_response(202)
                self.end_headers()
                jid = "j_zh" if has_zh else "j_auto"
                self.wfile.write(json.dumps({"job_id": jid, "status": "queued"}).encode())

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                if self.path.endswith("j_auto"):
                    resp = {"job_id": "j_auto", "status": "failed", "error": "korean tokenizer missing"}
                else:
                    resp = {
                        "job_id": "j_zh",
                        "status": "completed",
                        "result": {
                            "language": "Chinese",
                            "text": "大家好，欢迎来到今天的分享。",
                            "chunks": [{"start": 0.0, "end": 3.0, "text": "大家好，欢迎来到今天的分享。"}],
                        },
                    }
                self.wfile.write(json.dumps(resp).encode())

        srv, base = _make_fake_server(Handler)
        try:
            monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "k")
            core_settings.save({"asr": {"backend": "asr_server", "api_base": base}})
            ydl = _FakeYDL({"title": "中文分享会开场", "description": "", "duration": 10})
            with mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
                    mock.patch.object(local_asr, "_run", side_effect=_fake_ffmpeg_run()):
                got = local_asr.transcribe("srv_zh", "https://youtu.be/srv_zh", str(tmp_path), youtube_dl=ydl)
        finally:
            srv.shutdown()

        assert calls["langs"] == [None, "Chinese"]
        assert got["lang"] == "zh"

    def test_stop_flag_aborts_polling_immediately(self, tmp_path, monkeypatch):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(202)
                self.end_headers()
                self.wfile.write(json.dumps({"job_id": "j_slow", "status": "queued"}).encode())

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"job_id": "j_slow", "status": "processing"}).encode())

        srv, base = _make_fake_server(Handler)
        try:
            monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "k")
            core_settings.save({"asr": {"backend": "asr_server", "api_base": base}})
            wav = str(tmp_path / "a.wav")
            _write_silence_wav(wav, 1.0)
            ticks = {"n": 0}

            def stop_after_one():
                ticks["n"] += 1
                return ticks["n"] >= 3

            with pytest.raises(Stopped):
                asr_backends.transcribe_asr_server(
                    asr_backends.current_config(), wav, terms=[], title_is_chinese=False,
                    duration=60, stop_flag=stop_after_one,
                )
        finally:
            srv.shutdown()


class TestOpenAIAudioBackend:
    def test_compute_chunk_ranges_prefers_silence_cut(self):
        ranges = asr_backends.compute_chunk_ranges(
            1250.0, [200.0, 520.0, 580.0, 1100.0], max_seconds=600.0, overlap=1.0
        )
        assert ranges[0] == (0.0, 580.0)
        assert ranges[1][0] == 579.0 and ranges[1][1] == 1100.0
        assert ranges[2][0] == 1099.0 and ranges[2][1] == 1250.0

    def test_chunked_transcription_offsets_dedup_cache_and_retry(self, tmp_path, monkeypatch):
        """验证长音频分块：时间戳加绝对偏移、重叠段去重、429 重试、第 2 块失败重跑复用第 1 块缓存。"""
        hits = {"count": 0, "fail_second_once": True}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                hits["count"] += 1
                # 第 1 次请求模拟 429 限流，触发重试
                if hits["count"] == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    self.wfile.write(b"rate limit")
                    return
                if b"chunk_0000.wav" in raw:
                    resp = {
                        "language": "english",
                        "text": "First part. Overlap sentence.",
                        "segments": [
                            {"start": 0.0, "end": 4.0, "text": "First part."},
                            {"start": 8.0, "end": 10.0, "text": "Overlap sentence."},
                        ],
                    }
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(resp).encode())
                    return
                # 第 2 块第一次故意返回 400 不可重试错误，模拟中断，用于验证重跑时第 1 块走缓存
                if hits["fail_second_once"]:
                    hits["fail_second_once"] = False
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"simulated failure")
                    return
                resp = {
                    "language": "english",
                    "text": "Overlap sentence. Second part.",
                    "segments": [
                        # 块起始 9.0s，0.0..1.0 → 绝对 9.0..10.0，应被重叠去重
                        {"start": 0.0, "end": 1.0, "text": "Overlap sentence."},
                        # 绝对 11.0..15.0
                        {"start": 2.0, "end": 6.0, "text": "Second part."},
                    ],
                }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode())

        srv, base = _make_fake_server(Handler)
        try:
            monkeypatch.setenv("SPARK_ASR_API_KEY", "cloud-key")
            core_settings.save({
                "asr": {
                    "backend": "openai_audio",
                    "api_base": base,
                    "model": "whisper-large-v3-turbo",
                    "allow_cloud_upload": False,  # 127.0.0.1 本机测试不需外发开关
                }
            })
            wav = str(tmp_path / "long.wav")
            _write_silence_wav(wav, seconds=16.0)
            cache_dir = str(tmp_path / "cache")
            os.makedirs(cache_dir, exist_ok=True)

            def fake_split(ffmpeg, src, dst, start, dur):
                _write_silence_wav(dst, seconds=1.0)

            with mock.patch.object(asr_backends, "detect_silences", return_value=[10.0]), \
                    mock.patch.object(asr_backends, "_split_wav_chunk", side_effect=fake_split):
                # 第一轮：第 1 块（429 重试后成功并写块缓存），第 2 块失败
                with pytest.raises(RuntimeError, match="HTTP 400"):
                    asr_backends.transcribe_openai_audio(
                        asr_backends.current_config(), wav, video_id="vlong", cache_dir=cache_dir,
                        tmp_dir=str(tmp_path), ffmpeg="ffmpeg", terms=["Mistral"], duration=16.0,
                        max_chunk_seconds=10.0,
                    )
                hits_after_first_run = hits["count"]
                assert hits_after_first_run == 3  # 1(429) + 1(chunk0 ok) + 1(chunk1 400)
                assert os.path.isfile(os.path.join(cache_dir, "vlong.asr.chunks", "chunk_0000.json"))

                # 第二轮重跑：第 1 块直接复用缓存，只发 1 次请求给第 2 块
                cues, lang, full_text, model_tag, needs_punct = asr_backends.transcribe_openai_audio(
                    asr_backends.current_config(), wav, video_id="vlong", cache_dir=cache_dir,
                    tmp_dir=str(tmp_path), ffmpeg="ffmpeg", terms=["Mistral"], duration=16.0,
                    max_chunk_seconds=10.0,
                )
        finally:
            srv.shutdown()

        assert hits["count"] == hits_after_first_run + 1  # 第 1 块未重复请求
        assert not os.path.exists(os.path.join(cache_dir, "vlong.asr.chunks"))  # 完成后自动清理
        assert lang == "english"
        assert model_tag == "openai_audio:whisper-large-v3-turbo"
        assert needs_punct is False
        # 重叠句被去重，只剩 3 条且第 3 条时间戳加上了 9.0 秒偏移 → 00:00:11.000 --> 00:00:15.000
        assert [t for _, t in cues] == ["First part.", "Overlap sentence.", "Second part."]
        assert cues[2][0] == "00:00:11.000 --> 00:00:15.000"

    def test_openai_audio_timeout_and_stop_flag(self, tmp_path, monkeypatch):
        """验证超时重试耗尽报错，以及块间收到 stop_flag 立即停止。"""
        monkeypatch.setenv("SPARK_ASR_API_KEY", "k")
        core_settings.save({
            "asr": {"backend": "openai_audio", "api_base": "http://127.0.0.1:9", "model": "whisper-large-v3-turbo"}
        })
        wav = str(tmp_path / "a.wav")
        _write_silence_wav(wav, 1.0)
        # 收到停止信号直接抛 Stopped
        with pytest.raises(Stopped):
            asr_backends.transcribe_openai_audio(
                asr_backends.current_config(), wav, video_id="vstop", cache_dir=str(tmp_path),
                tmp_dir=str(tmp_path), ffmpeg="ffmpeg", terms=[], duration=1.0, stop_flag=lambda: True,
            )
        # 底层超时耗尽重试抛 RuntimeError：补丁打在真正发请求的 _NO_REDIRECT_OPENER.open 上，
        # 不能打 urllib.request.urlopen（代码不走它，那样测的只是 127.0.0.1:9 拒绝连接）
        opener = mock.Mock(side_effect=socket.timeout("timed out"))
        with mock.patch.object(asr_backends._NO_REDIRECT_OPENER, "open", opener):
            with pytest.raises(RuntimeError, match="连接失败.*timed out"):
                asr_backends.transcribe_openai_audio(
                    asr_backends.current_config(), wav, video_id="vto", cache_dir=str(tmp_path),
                    tmp_dir=str(tmp_path), ffmpeg="ffmpeg", terms=[], duration=1.0,
                )
        assert opener.call_count == asr_backends.RETRY_ATTEMPTS   # 3 次都真的超时了
        assert all(c.kwargs.get("timeout") for c in opener.call_args_list)


def _submit_server(responses):
    """假识别服务：POST 按 responses 依次回 status 码（0 = 读完请求体后直接断开连接），记录 POST 次数。"""
    state = {"post": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            code = responses[min(state["post"], len(responses) - 1)]
            state["post"] += 1
            if code == 0:
                self.connection.close()
                self.close_connection = True
                return
            self.send_response(code)
            self.end_headers()
            body = {"job_id": "j1", "status": "queued"} if code == 202 else {"detail": "x"}
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"status": "completed", "result": {"language": "en", "text": "ok."}}).encode())

    srv, base = _make_fake_server(Handler)
    return srv, base, state


class TestServerSubmitRetryPolicy:
    def _run(self, tmp_path, monkeypatch, responses):
        monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "k")
        srv, base, state = _submit_server(responses)
        wav = str(tmp_path / "a.wav")
        _write_silence_wav(wav, 0.5)
        try:
            core_settings.save({"asr": {"backend": "asr_server", "api_base": base}})
            cfg = asr_backends.current_config()
            try:
                res = asr_backends._server_submit_and_poll(cfg, wav, terms=[], language=None, timeout=60.0, stop_flag=None)
                return res, None, state
            except RuntimeError as e:
                return None, e, state
        finally:
            srv.shutdown()

    def test_submit_500_is_not_retried(self, tmp_path, monkeypatch):
        res, err, state = self._run(tmp_path, monkeypatch, [500])
        assert err is not None and "HTTP 500" in str(err)
        assert state["post"] == 1

    def test_submit_503_is_retried(self, tmp_path, monkeypatch):
        res, err, state = self._run(tmp_path, monkeypatch, [503, 429, 202])
        assert err is None and res["text"] == "ok."
        assert state["post"] == 3

    def test_submit_connection_reset_is_not_retried(self, tmp_path, monkeypatch):
        res, err, state = self._run(tmp_path, monkeypatch, [0, 202])
        assert err is not None and "连接失败" in str(err)
        assert state["post"] == 1

    def test_submit_timeout_short_and_not_retried(self, tmp_path, monkeypatch):
        wav = str(tmp_path / "a.wav")
        _write_silence_wav(wav, 0.5)
        monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "k")
        core_settings.save({"asr": {"backend": "asr_server", "api_base": "http://127.0.0.1:9"}})
        opener = mock.Mock(side_effect=socket.timeout("timed out"))
        with mock.patch.object(asr_backends._NO_REDIRECT_OPENER, "open", opener):
            with pytest.raises(RuntimeError, match="连接失败"):
                asr_backends._server_submit_and_poll(asr_backends.current_config(), wav, terms=[], language=None,
                                                  timeout=3600.0, stop_flag=None)
        assert opener.call_count == 1
        assert opener.call_args.kwargs["timeout"] == asr_backends.SUBMIT_TIMEOUT <= 30.0

    def test_polling_keeps_retrying_5xx(self):
        calls = {"n": 0}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"status": "ok"}'

        def opener(req, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)
            return Resp()

        with mock.patch.object(asr_backends._NO_REDIRECT_OPENER, "open", side_effect=opener):
            assert asr_backends._http_json("http://127.0.0.1:9/jobs/x")["status"] == "ok"
        assert calls["n"] == 3


# ---------------------------------------------------------------- 「字幕来源」按这份转写实际用的后端写

_LOCAL_LINE = "- 字幕来源：YouTube 上没有字幕，下载音频后本地语音识别（Qwen3-ASR 1.7B，en），可能存在识别误差"


def _render_source_line(entry_extra: dict) -> str:
    entry = {"title": "T", "url": "https://youtu.be/x", "duration": 60, "id": "x", "sub_kind": "asr", **entry_extra}
    md = pipeline.render_transcript_md(entry, "S", [(0.0, "hello")], None, "en")
    return next(ln for ln in md.splitlines() if ln.startswith("- 字幕来源："))


def _write_asr_cache(cache_dir, vid, meta):
    local_asr.write_vtt(os.path.join(cache_dir, f"{vid}.asr.vtt"), [("00:00:00.000 --> 00:00:01.000", "hello")])
    with open(os.path.join(cache_dir, f"{vid}.asr.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)


class TestTranscriptSourceLabel:
    def test_local_cli_wording_is_byte_identical(self):
        assert _render_source_line({}) == _LOCAL_LINE
        assert _render_source_line({"asr_backend": "local_cli"}) == _LOCAL_LINE
        assert local_asr.ASR_LABEL == "Qwen3-ASR 1.7B"
        assert local_asr.active_label() == "未配置语音识别"   # T3：没选识别服务，不再有本机识别

    def test_asr_server_and_openai_wording_no_host_no_local(self):
        srv = _render_source_line({"asr_backend": "asr_server", "asr_model": "Qwen/Qwen3-ASR-1.7B"})
        assert srv == "- 字幕来源：YouTube 上没有字幕，下载音频后用语音识别服务识别（Qwen/Qwen3-ASR-1.7B，en），可能存在识别误差"
        srv_unknown = _render_source_line({"asr_backend": "asr_server"})
        assert "（未注明模型，en）" in srv_unknown
        oa = _render_source_line({"asr_backend": "openai_audio", "asr_model": "whisper-large-v3-turbo"})
        assert oa == "- 字幕来源：YouTube 上没有字幕，下载音频后用云端语音识别（whisper-large-v3-turbo，en），可能存在识别误差"
        for line in (srv, srv_unknown, oa):
            assert "本地" not in line and "http" not in line and "127.0.0.1" not in line and ":8" not in line

    def test_labels_never_contain_host_even_when_configured(self, monkeypatch):
        monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "k")
        monkeypatch.setenv("SPARK_ASR_API_KEY", "k")
        texts = []
        core_settings.save({"asr": {"backend": "asr_server", "api_base": "http://192.168.1.50:8765",
                                    "model": "ignored", "allow_cloud_upload": True}})
        texts += [*local_asr.active_source(), asr_backends.label()]
        core_settings.save({"asr": {"backend": "openai_audio", "api_base": "https://api.groq.com/openai/v1",
                                    "model": "whisper-large-v3-turbo", "allow_cloud_upload": True}})
        texts += [*local_asr.active_source(), asr_backends.label()]
        joined = " ".join(texts).lower()
        assert "192.168" not in joined and "8765" not in joined and "groq" not in joined and "http" not in joined
        assert "ignored" not in joined   # asr_server 不看 asr.model，标签不能冒充

    def test_cache_backend_wins_over_current_settings(self, tmp_path, monkeypatch):
        cache = str(tmp_path)
        _write_asr_cache(cache, "a", {"lang": "en", "model": "asr_server:Qwen/Qwen3-ASR-1.7B", "backend": "asr_server"})
        _write_asr_cache(cache, "b", {"lang": "en", "model": "Qwen/Qwen3-ASR-1.7B"})   # 旧缓存：没有 backend 键 = local_cli
        # 设置切到别的后端之后再渲染
        core_settings.save({"asr": {"backend": "openai_audio", "api_base": "http://127.0.0.1:9",
                                    "model": "whisper-large-v3-turbo"}})
        entry_a = {"sub_kind": "asr"}
        pipeline._carry_asr_source(entry_a, local_asr.cached("a", cache))
        assert "用语音识别服务识别（Qwen/Qwen3-ASR-1.7B，en）" in _render_source_line(entry_a)
        entry_b = {"sub_kind": "asr"}
        pipeline._carry_asr_source(entry_b, local_asr.cached("b", cache))
        assert _render_source_line(entry_b) == _LOCAL_LINE
        core_settings.save({"asr": {"backend": "asr_server", "api_base": "http://127.0.0.1:8765"}})
        assert _render_source_line(entry_b) == _LOCAL_LINE   # 切到 asr_server 后 local_cli 的稿子仍写本地

    def test_reused_transcript_keeps_its_original_backend(self):
        for backend, model in (("asr_server", "Qwen/Qwen3-ASR-1.7B"), ("openai_audio", "whisper-1"), ("asr_server", "")):
            line = _render_source_line({"asr_backend": backend, "asr_model": model})
            entry = {}
            pipeline._asr_source_from_note(entry, line)
            assert (entry["asr_backend"], entry["asr_model"]) == (backend, model)
            assert _render_source_line(entry) == line
        entry = {}
        pipeline._asr_source_from_note(entry, _LOCAL_LINE)
        assert entry == {"asr_backend": "local_cli", "asr_model": ""}

    def test_server_transcribe_records_server_model_from_health(self, tmp_path, monkeypatch):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(202)
                self.end_headers()
                self.wfile.write(b'{"job_id": "j"}')

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                if self.path == "/health":
                    self.wfile.write(b'{"status": "ok", "model": "Qwen/Qwen3-ASR-0.6B"}')
                else:
                    self.wfile.write(b'{"status": "completed", "result": {"language": "en", "text": "Hi."}}')

        srv, base = _make_fake_server(Handler)
        try:
            monkeypatch.setenv("SPARK_ASR_SERVER_API_KEY", "k")
            core_settings.save({"asr": {"backend": "asr_server", "api_base": base, "model": "ignored-model"}})
            ydl = _FakeYDL({"title": "Talk", "description": "", "duration": 10})
            with mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
                    mock.patch.object(local_asr, "_run", side_effect=_fake_ffmpeg_run()):
                got = local_asr.transcribe("h1", "https://youtu.be/h1", str(tmp_path), youtube_dl=ydl)
        finally:
            srv.shutdown()
        assert got["asr_backend"] == "asr_server" and got["asr_model"] == "Qwen/Qwen3-ASR-0.6B"



def test_clean_model_name():
    c = asr_backends.clean_model_name
    assert c("Qwen/Qwen3-ASR-1.7B") == "Qwen/Qwen3-ASR-1.7B"
    assert c("/Users/x/models/Qwen3-ASR-1.7B/") == "Qwen3-ASR-1.7B"
    assert c("~/models/mlx-asr") == "mlx-asr"
    assert c("Qwen3\nASR\x00x\x1b[31m") == "Qwen3 ASR x [31m"
    assert c("模型（甲，乙）") == "模型（甲乙"
    assert c("a" * 200) == "a" * asr_backends.MODEL_NAME_MAX_CHARS
    assert c(None) == "" and c(123) == "123"


def test_health_model_name_is_cleaned_before_it_reaches_the_note(monkeypatch):
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    body = json.dumps({"model": "/Users/me/models/Qwen3-ASR-1.7B，坏）\n第二行"}).encode()
    monkeypatch.setattr(asr_backends._NO_REDIRECT_OPENER, "open", lambda req, timeout=None: Resp(body))
    cfg = asr_backends.ASRConfig(backend="asr_server", api_base="http://127.0.0.1:8765", model="", api_key="",
                                 allow_cloud_upload=False)
    name = asr_backends._server_model(cfg)
    assert name == "Qwen3-ASR-1.7B坏 第二行"
    line = _render_source_line({"asr_backend": "asr_server", "asr_model": name})
    entry = {}
    pipeline._asr_source_from_note(entry, line)
    assert entry == {"asr_backend": "asr_server", "asr_model": name}
