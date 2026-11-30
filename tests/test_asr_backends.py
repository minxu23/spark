"""T1：语音识别改走 API（mlx-qwen3-asr serve 与通用 /v1/audio/transcriptions）验收测试。

全部使用 127.0.0.1 本地假 HTTP 服务，不启动真实识别服务、不联网、不碰真实设置。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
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
    def test_defaults_keep_local_cli_and_cloud_upload_disabled(self):
        cfg = asr_backends.current_config()
        assert cfg.backend == "local_cli"
        assert cfg.allow_cloud_upload is False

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
        assert any(b["key"] == "mlx_server" for b in desc["asr_backends"])
        assert "mlx_server" in desc["asr_keys"] and "openai_audio" in desc["asr_keys"]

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

    def test_local_mlx_server_does_not_require_cloud_upload_toggle(self, monkeypatch):
        monkeypatch.setenv("MLX_ASR_API_KEY", "local-key")
        core_settings.save({"asr": {"backend": "mlx_server", "api_base": "http://127.0.0.1:8765"}})
        assert asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg") == ""

    def test_remote_mlx_server_requires_cloud_upload_toggle(self, monkeypatch):
        monkeypatch.setenv("MLX_ASR_API_KEY", "remote-key")
        core_settings.save({
            "asr": {
                "backend": "mlx_server",
                "api_base": "http://192.168.1.50:8765",
                "allow_cloud_upload": False,
            }
        })
        reason = asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg")
        assert "音频外发" in reason and "192.168.1.50:8765" in reason
        core_settings.save({
            "asr": {
                "backend": "mlx_server",
                "api_base": "http://192.168.1.50:8765",
                "allow_cloud_upload": True,
            }
        })
        assert asr_backends.unavailable_reason(asr_backends.current_config(), ffmpeg="ffmpeg") == ""


class TestMLXServerBackend:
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
            monkeypatch.setenv("MLX_ASR_API_KEY", "secret-mlx-key")
            core_settings.save({"asr": {"backend": "mlx_server", "api_base": base}})
            ydl = _FakeYDL({"title": "Opening keynote", "description": "Mistral AI", "duration": 10})
            with mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
                    mock.patch.object(local_asr, "_run", side_effect=_fake_ffmpeg_run()):
                got = local_asr.transcribe("mlx1", "https://youtu.be/mlx1", str(tmp_path), youtube_dl=ydl)
        finally:
            srv.shutdown()

        assert state["auth"] == "Bearer secret-mlx-key"
        assert b'name="timestamps"' in state["body"] and b"true" in state["body"]
        assert b'name="context"' in state["body"]
        assert got["kind"] == "asr" and got["lang"] == "en"
        cues = local_asr.parse_vtt(open(got["path"], encoding="utf-8").read())
        assert len(cues) == 2
        assert cues[0][1] == "Hello, world!"
        assert cues[1][1] == "Welcome to Mistral."
        meta = json.load(open(tmp_path / "mlx1.asr.json", encoding="utf-8"))
        assert meta["backend"] == "mlx_server"
        assert meta["model"].startswith("mlx_server:")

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
            monkeypatch.setenv("MLX_ASR_API_KEY", "k")
            core_settings.save({"asr": {"backend": "mlx_server", "api_base": base}})
            ydl = _FakeYDL({"title": "中文分享会开场", "description": "", "duration": 10})
            with mock.patch.object(local_asr, "ffmpeg_path", return_value="ffmpeg"), \
                    mock.patch.object(local_asr, "_run", side_effect=_fake_ffmpeg_run()):
                got = local_asr.transcribe("mlx_zh", "https://youtu.be/mlx_zh", str(tmp_path), youtube_dl=ydl)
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
            monkeypatch.setenv("MLX_ASR_API_KEY", "k")
            core_settings.save({"asr": {"backend": "mlx_server", "api_base": base}})
            wav = str(tmp_path / "a.wav")
            _write_silence_wav(wav, 1.0)
            ticks = {"n": 0}

            def stop_after_one():
                ticks["n"] += 1
                return ticks["n"] >= 3

            with pytest.raises(Stopped):
                asr_backends.transcribe_mlx_server(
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
        # 底层超时耗尽重试抛 RuntimeError
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with pytest.raises(RuntimeError, match="连接失败"):
                asr_backends.transcribe_openai_audio(
                    asr_backends.current_config(), wav, video_id="vto", cache_dir=str(tmp_path),
                    tmp_dir=str(tmp_path), ffmpeg="ffmpeg", terms=[], duration=1.0,
                )
