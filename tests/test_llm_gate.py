"""A3 第 1 批：Ollama 闸门（core/llm_gate）单元测试、跨进程测试与重任务入口集成测试。

绝不向真实 Ollama（localhost:11434）发请求，所有模型调用均使用本地替身。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import pytest

from core import llm as core_llm
from core import llm_gate
from core import settings as core_settings


@pytest.fixture(autouse=True)
def _fast_gate_poll(monkeypatch):
    """测试里加快轮询间隔，免得每条等待测试白等几百毫秒。"""
    monkeypatch.setattr(llm_gate, "POLL_SECONDS", 0.02)


class TestNormaliseAndGateKey:
    def test_normalise_loopback_and_path(self):
        assert llm_gate.normalise("http://localhost:11434") == "http://127.0.0.1:11434"
        assert llm_gate.normalise("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
        assert llm_gate.normalise("http://127.0.0.1:11434/v1/chat/completions") == "http://127.0.0.1:11434"
        assert llm_gate.normalise("HTTP://LOCALHOST:11434/api/chat") == "http://127.0.0.1:11434"
        assert llm_gate.normalise("http://[::1]:11434/v1") == "http://127.0.0.1:11434"
        assert llm_gate.normalise("localhost:11434") == "http://127.0.0.1:11434"

    def test_gate_key_backends(self):
        assert llm_gate.gate_key("ollama", "") == "http://127.0.0.1:11434"
        assert llm_gate.gate_key("ollama", "http://192.168.1.9:11434/") == "http://192.168.1.9:11434"
        # OpenAI 兼容 / OpenRouter 指向默认 Ollama 地址时受管
        assert llm_gate.gate_key("openai_compatible", "http://localhost:11434/v1") == "http://127.0.0.1:11434"
        assert llm_gate.gate_key("openrouter", "http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434"
        # 云端地址不受管
        assert llm_gate.gate_key("openai_compatible", "https://api.openai.com/v1") is None
        assert llm_gate.gate_key("openrouter", "https://openrouter.ai/api/v1") is None
        assert llm_gate.gate_key("openrouter", "") is None
        # 非 Ollama 后端不受管
        assert llm_gate.gate_key("cli", "http://127.0.0.1:11434") is None
        assert llm_gate.gate_key("anthropic", "http://127.0.0.1:11434") is None

    def test_gate_key_follows_custom_ollama_setting(self):
        core_settings.save({"ai": {"api_bases": {"ollama": "http://192.168.1.88:11434"}}})
        assert llm_gate.gate_key("openai_compatible", "http://192.168.1.88:11434/v1") == "http://192.168.1.88:11434"
        # 改了设置里的地址后，127.0.0.1 不再被 openai_compatible 当成 Ollama
        assert llm_gate.gate_key("openai_compatible", "http://127.0.0.1:11434/v1") is None

    def test_non_ollama_does_not_create_lock_file(self):
        from core import manifest
        lock_dir = manifest.lock_dir()
        before = set(os.listdir(lock_dir)) if os.path.isdir(lock_dir) else set()
        with llm_gate.hold_for("anthropic", "https://api.anthropic.com"):
            with llm_gate.request("cli", ""):
                pass
        after = set(os.listdir(lock_dir)) if os.path.isdir(lock_dir) else set()
        assert after == before


class TestGateMutualExclusion:
    def test_two_tasks_two_models_never_overlap(self):
        """两个任务用两个模型指向同一个 Ollama 地址：同一时刻只有一个任务在用。"""
        addr = "http://localhost:11434"
        events: list[tuple[str, str]] = []
        active = 0
        max_active = 0
        waited = threading.Event()
        first_entered = threading.Event()
        release_first = threading.Event()
        mu = threading.Lock()

        def task(name: str, backend: str, api_base: str):
            nonlocal active, max_active
            on_wait = waited.set if name == "task2" else None
            with llm_gate.hold_for(backend, api_base, on_wait=on_wait):
                with mu:
                    active += 1
                    max_active = max(max_active, active)
                    events.append(("enter", name))
                if name == "task1":
                    first_entered.set()
                    release_first.wait(timeout=3)
                else:
                    time.sleep(0.05)
                with mu:
                    events.append(("leave", name))
                    active -= 1

        t1 = threading.Thread(target=task, args=("task1", "ollama", addr))
        t2 = threading.Thread(target=task, args=("task2", "openai_compatible", "http://127.0.0.1:11434/v1"))
        t1.start()
        assert first_entered.wait(timeout=2)
        t2.start()
        assert waited.wait(timeout=2), "第二个任务应该触发 on_wait"
        release_first.set()
        t1.join(timeout=3)
        t2.join(timeout=3)

        assert max_active == 1
        assert events == [("enter", "task1"), ("leave", "task1"), ("enter", "task2"), ("leave", "task2")]

    def test_waiting_task_exits_promptly_on_stop_flag(self):
        addr = "http://127.0.0.1:11434"
        stop = threading.Event()
        holder_entered = threading.Event()
        release_holder = threading.Event()
        waited = threading.Event()
        caught: list[BaseException] = []

        def holder():
            with llm_gate.hold(addr):
                holder_entered.set()
                release_holder.wait(timeout=5)

        def waiter():
            try:
                with llm_gate.hold(addr, stop_flag=stop.is_set, on_wait=waited.set):
                    pass
            except BaseException as exc:
                caught.append(exc)

        t1 = threading.Thread(target=holder)
        t2 = threading.Thread(target=waiter)
        t1.start()
        assert holder_entered.wait(timeout=2)
        t2.start()
        assert waited.wait(timeout=2)
        t0 = time.monotonic()
        stop.set()
        t2.join(timeout=2)
        elapsed = time.monotonic() - t0
        release_holder.set()
        t1.join(timeout=2)

        assert len(caught) == 1 and isinstance(caught[0], core_llm.Stopped)
        assert elapsed < 1.0

    def test_reentrant_hold_and_carry_in_thread_pool(self):
        addr = "http://127.0.0.1:11434"
        with llm_gate.hold(addr):
            assert llm_gate.holds(addr)
            # 同一个持有者嵌套 hold 不锁死
            with llm_gate.hold("http://localhost:11434/v1"):
                assert llm_gate.holds(addr)
            assert llm_gate.holds(addr)

            # 工作线程通过 carry 继承持有者身份
            def worker(_):
                return llm_gate.holds(addr)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                assert list(pool.map(llm_gate.carry(worker), [1, 2])) == [True, True]
        assert not llm_gate.holds(addr)

    def test_try_hold_busy_returns_none_and_idle_succeeds(self):
        addr = "http://127.0.0.1:11434"
        entered = threading.Event()
        release = threading.Event()

        def holder():
            with llm_gate.hold(addr):
                entered.set()
                release.wait(timeout=3)

        t = threading.Thread(target=holder)
        t.start()
        assert entered.wait(timeout=2)
        assert llm_gate.try_hold(addr) is None
        release.set()
        t.join(timeout=2)

        got = llm_gate.try_hold(addr)
        assert got is not None
        with got:
            assert llm_gate.holds(addr)
        assert not llm_gate.holds(addr)

    def test_released_yields_gate_during_pause_and_reacquires(self):
        addr = "http://127.0.0.1:11434"
        paused_entered = threading.Event()
        resume = threading.Event()
        other_ran = threading.Event()
        reacquired = threading.Event()

        def main_task():
            with llm_gate.hold(addr):
                with llm_gate.released():
                    paused_entered.set()
                    resume.wait(timeout=3)
                assert llm_gate.holds(addr)
                reacquired.set()

        t = threading.Thread(target=main_task)
        t.start()
        assert paused_entered.wait(timeout=2)

        # 暂停期间另一个任务可以立刻拿到闸门
        got = llm_gate.try_hold(addr)
        assert got is not None
        with got:
            other_ran.set()
            resume.set()
            time.sleep(0.06)
            # 另一任务还没释放前，主任务不会提前拿回
            assert not reacquired.is_set()

        assert other_ran.is_set()
        assert reacquired.wait(timeout=2)
        t.join(timeout=2)

    def test_cross_process_flock_blocks_until_other_process_releases(self):
        """两个进程通过文件锁互斥：子进程持锁期间本进程被挡住，子进程释放后立刻拿到。"""
        addr = "http://127.0.0.1:11434"
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = (
            "import sys, time\n"
            "from core import llm_gate\n"
            "with llm_gate.hold('http://localhost:11434'):\n"
            "    print('LOCKED', flush=True)\n"
            "    sys.stdin.readline()\n"
            "print('RELEASED', flush=True)\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env, cwd=repo_root,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            line = proc.stdout.readline().strip()
            assert line == "LOCKED", f"子进程未拿到锁：{proc.stderr.read() if proc.stderr else ''}"

            # 另一个进程占着锁时，try_hold 拿不到
            assert llm_gate.try_hold(addr) is None

            # hold 会阻塞并触发 on_wait，直到子进程释放
            waited = threading.Event()
            acquired = threading.Event()

            def waiter():
                with llm_gate.hold(addr, on_wait=waited.set):
                    acquired.set()

            t = threading.Thread(target=waiter)
            t.start()
            assert waited.wait(timeout=2)
            assert not acquired.is_set()

            proc.stdin.write("\n")
            proc.stdin.flush()
            assert acquired.wait(timeout=3)
            t.join(timeout=2)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)


class TestCompleteRequestLayer:
    def test_complete_passes_through_gate_for_ollama_and_openai_compat(self, monkeypatch):
        """core.llm.complete 在 ollama 与指向 Ollama 的 openai_compatible 后端上走请求层闸门。"""
        seen: list[tuple[str, str]] = []
        orig_request = llm_gate.request

        def spy_request(backend, api_base="", stop_flag=None):
            seen.append((backend, api_base))
            return orig_request(backend, api_base, stop_flag)

        monkeypatch.setattr(llm_gate, "request", spy_request)
        monkeypatch.setattr(core_llm, "_call_ollama_api", lambda *a, **k: "ok-ollama")
        monkeypatch.setattr(core_llm, "_call_openai_compatible_api", lambda *a, **k: "ok-compat")

        assert core_llm.complete("hi", "ollama", model="qwen3") == "ok-ollama"
        assert core_llm.complete("hi", "openai_compatible", api_key="k", model="qwen3",
                                 api_base="http://localhost:11434/v1") == "ok-compat"
        assert ("ollama", "") in seen
        assert ("openai_compatible", "http://localhost:11434/v1") in seen


class TestHeavyJobEntryPoints:
    def test_summit_simple_job_waits_and_stops_cleanly(self):
        from apps.summit2md import server as s_server

        addr = "http://127.0.0.1:11434"
        entered = threading.Event()
        release = threading.Event()
        ran = threading.Event()

        def holder():
            with llm_gate.hold(addr):
                entered.set()
                release.wait(timeout=5)

        t = threading.Thread(target=holder)
        t.start()
        assert entered.wait(timeout=2)
        try:
            # 传 config=dict 形态也能识别出 Ollama 地址并等闸门
            job_id = s_server._start_simple_job(
                lambda stop_flag, config: ran.set() or {"ok": True},
                config={"backend": "ollama", "api_base": addr, "model": "m"},
            )
            assert job_id is not None
            time.sleep(0.08)
            assert not ran.is_set()
            with s_server.SIMPLE_JOBS_LOCK:
                s_server.SIMPLE_JOBS[job_id]["stop_requested"] = True
            for _ in range(50):
                with s_server.SIMPLE_JOBS_LOCK:
                    if s_server.SIMPLE_JOBS[job_id]["done"]:
                        break
                time.sleep(0.03)
            with s_server.SIMPLE_JOBS_LOCK:
                job = dict(s_server.SIMPLE_JOBS[job_id])
            assert job["done"] is True
            assert job["stopped"] is True
            assert not ran.is_set()
        finally:
            release.set()
            t.join(timeout=2)

    def test_notes2insight_run_job_waits_and_stops_cleanly(self, tmp_path):
        from apps.notes2insight import pipeline as n_pipeline
        from apps.notes2insight import server as n_server

        addr = "http://127.0.0.1:11434"
        entered = threading.Event()
        release = threading.Event()

        def holder():
            with llm_gate.hold(addr):
                entered.set()
                release.wait(timeout=5)

        t = threading.Thread(target=holder)
        t.start()
        assert entered.wait(timeout=2)
        try:
            job_id = n_server._new_job("report", 1, "init")
            cfg = n_pipeline.RunConfig(
                topic="测试", notes=[], vault_root=str(tmp_path), output_dir=str(tmp_path),
                backend="ollama", api_base=addr, model="qwen3",
            )
            worker = threading.Thread(target=n_server._run_job, args=(job_id, cfg))
            worker.start()
            time.sleep(0.08)
            with n_server.JOBS_LOCK:
                n_server.JOBS[job_id]["stop_requested"] = True
            worker.join(timeout=2)
            with n_server.JOBS_LOCK:
                job = dict(n_server.JOBS[job_id])
            assert job["done"] is True
            assert job["stopped"] is True
        finally:
            release.set()
            t.join(timeout=2)

    def test_summit_map_parallel_carries_gate_holder(self):
        from apps.summit2md import pipeline as s_pipeline

        addr = "http://127.0.0.1:11434"
        with llm_gate.hold(addr):
            seen = s_pipeline._map_parallel(lambda x: llm_gate.holds(addr), [1, 2, 3])
        assert seen == [True, True, True]


class TestBatch2TryHoldAndScripts:
    def _hold_in_thread(self, addr: str = "http://127.0.0.1:11434"):
        entered = threading.Event()
        release = threading.Event()

        def holder():
            with llm_gate.hold(addr):
                entered.set()
                release.wait(timeout=5)

        t = threading.Thread(target=holder)
        t.start()
        assert entered.wait(timeout=2)
        return t, release

    def test_try_hold_for_handoff_to_worker_thread(self):
        addr = "http://127.0.0.1:11434"
        held = llm_gate.try_hold_for("ollama", addr)
        assert held is not None
        # 主线程未进入 with 时已占锁，别处拿不到
        assert llm_gate.try_hold_for("ollama", addr) is None

        seen = []

        def worker():
            with held:
                seen.append(llm_gate.holds(addr))

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2)
        assert seen == [True]
        # 后台线程退出 with 后已释放
        again = llm_gate.try_hold_for("ollama", addr)
        assert again is not None
        with again:
            pass

    def test_review_and_discuss_return_429_when_ollama_busy(self):
        from apps.review import server as r_server

        core_settings.save({"ai": {"backend": "ollama", "models": {"ollama": "qwen3"}}})
        t, release = self._hold_in_thread()
        try:
            client = r_server.app.test_client()
            resp1 = client.post("/api/run", json={"kind": "reading", "days": 7})
            assert resp1.status_code == 429
            assert llm_gate.BUSY_MESSAGE in resp1.get_json()["error"]

            resp2 = client.post("/api/discuss", json={"question": "最近看了什么", "history": []})
            assert resp2.status_code == 429
            assert llm_gate.BUSY_MESSAGE in resp2.get_json()["error"]
        finally:
            release.set()
            t.join(timeout=2)

    def test_clip_and_track_fill_raise_busy_when_ollama_busy(self, tmp_path, monkeypatch):
        from core import clip_capture, remote_tasks, track_translate, vault

        monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
        core_settings.save({"ai": {"backend": "ollama", "models": {"ollama": "qwen3"}}})
        clip_file = tmp_path / "Spark" / "剪藏" / "demo.md"
        clip_file.parent.mkdir(parents=True)
        clip_file.write_text("---\ntitle: demo\n---\n\n## 正文\n\nHello world.\n", encoding="utf-8")
        track_file = tmp_path / "Spark" / "信息跟进" / "Sub" / "art.md"
        track_file.parent.mkdir(parents=True)
        track_file.write_text("# art\n\n## 小结\n\n- x\n\n## 原文\n\nHello world.\n", encoding="utf-8")

        t, release = self._hold_in_thread()
        try:
            with pytest.raises(remote_tasks.TaskError, match="Ollama"):
                clip_capture.start_fill({"paths": ["Spark/剪藏/demo.md"], "mode": "fill"})
            with pytest.raises(remote_tasks.TaskError, match="Ollama"):
                track_translate.start_fill({"paths": ["Spark/信息跟进/Sub/art.md"]})
        finally:
            release.set()
            t.join(timeout=2)

    def test_reader_draft_returns_409_when_ollama_busy(self, tmp_path, monkeypatch):
        from apps.reader import server as rd_server

        monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
        core_settings.save({"ai": {"backend": "ollama", "models": {"ollama": "qwen3"}}})
        note = tmp_path / "Spark" / "剪藏" / "a.md"
        note.parent.mkdir(parents=True)
        note.write_text("---\ntitle: a\n---\n\n==一段划线==\n", encoding="utf-8")

        monkeypatch.setattr(rd_server, "_note_target", lambda data: str(note))
        t, release = self._hold_in_thread()
        try:
            client = rd_server.app.test_client()
            resp = client.post("/api/reflection/draft", json={"path": "Spark/剪藏/a.md"})
            assert resp.status_code == 409
            assert llm_gate.BUSY_MESSAGE in resp.get_json()["error"]
        finally:
            release.set()
            t.join(timeout=2)

    def test_sync_endpoints_return_409_when_ollama_busy(self, tmp_path, monkeypatch):
        from apps.notes2insight import server as n_server
        from apps.summit2md import server as s_server

        t, release = self._hold_in_thread()
        try:
            # 1. notes2insight /api/focus_from_topic
            n_client = n_server.app.test_client()
            r1 = n_client.post("/api/focus_from_topic", json={
                "topic": "Agent", "meaning": "AI Agent", "backend": "ollama", "model": "qwen3",
            })
            assert r1.status_code == 409
            assert llm_gate.BUSY_MESSAGE in r1.get_json()["error"]

            # 2. summit2md /api/subscriptions/<id>/plan/discuss
            with mock.patch.object(s_server, "_podcast_sub", return_value=({"id": "s1", "name": "Test"}, None)):
                s_client = s_server.app.test_client()
                r2 = s_client.post("/api/subscriptions/s1/plan/discuss", json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "backend": "ollama", "model": "qwen3",
                })
                assert r2.status_code == 409
                assert llm_gate.BUSY_MESSAGE in r2.get_json()["error"]
        finally:
            release.set()
            t.join(timeout=2)

    def test_cli_script_fill_translations_waits_for_gate(self, tmp_path, monkeypatch):
        from apps.summit2md import fill_translations

        speech = tmp_path / "ep.md"
        speech.write_text("# ep\n\nEnglish paragraph without translation.\n", encoding="utf-8")
        ran = threading.Event()
        waited = threading.Event()
        orig_hold_for = llm_gate.hold_for

        def spy_hold_for(backend, api_base="", stop_flag=None, on_wait=None):
            def wrapped_wait():
                waited.set()
                if on_wait:
                    on_wait()
            return orig_hold_for(backend, api_base, stop_flag=stop_flag, on_wait=wrapped_wait)

        monkeypatch.setattr(llm_gate, "hold_for", spy_hold_for)
        monkeypatch.setattr(fill_translations, "fill", lambda *a, **k: ran.set() or 1)

        t, release = self._hold_in_thread()
        try:
            cli_t = threading.Thread(
                target=fill_translations.main,
                args=(["--file", str(speech), "--backend", "ollama", "--model", "qwen3"],),
            )
            cli_t.start()
            assert waited.wait(timeout=2), "命令行脚本应排队等待 Ollama 闸门"
            assert not ran.is_set()
            release.set()
            cli_t.join(timeout=3)
            assert ran.is_set()
        finally:
            release.set()
            t.join(timeout=2)
