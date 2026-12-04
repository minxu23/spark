"""云端第 8b 批：worker 进程的钥匙卫生（cloud/worker/env_keys.py）。

- 钥匙读进内存后从 os.environ 删掉，真实子进程（subprocess、os.system、posix_spawn）的环境里没有。
- Linux 上 prctl(PR_SET_DUMPABLE, 0)；非 Linux 空操作；失败只记一行日志，worker 照常启动。
- 钥匙不进 repr、str、报错、日志。

钥匙都是假的；断言失败时也不把钥匙原文带进报告（先算出真假，再 assert）。
数据根目录在 tmp_path，不联网。
"""

from __future__ import annotations

import json
import os
import pathlib
import pickle
import shlex
import subprocess
import sys

import pytest

from cloud import config
from cloud.__main__ import main
from cloud.processing import policy
from cloud.worker import env_keys
from cloud.worker import main as worker_main
from tests.test_cloud_processing import offline_child_env

ROOT = pathlib.Path(__file__).resolve().parent.parent

FAKE_OR = "or-fake-8b-1f2e3d4c5b6a7980"
FAKE_ASR = "asr-fake-8b-0a9b8c7d6e5f4321"
NAMES = (policy.ENV_OPENROUTER_KEY, policy.ENV_ASR_KEY)


def _leaks(text: str) -> list[str]:
    """text 里出现了哪把假钥匙，只写「假钥匙 N」，不写原文。"""
    return [f"假钥匙 {i}" for i, v in enumerate((FAKE_OR, FAKE_ASR)) if v in text]


def _in_env_dump(text: str) -> list[str]:
    """子进程打印的环境里出现了哪些：变量名照写，钥匙只写「假钥匙 N」。"""
    return [n for n in NAMES if n in text] + _leaks(text)


@pytest.fixture
def keys_in_env(monkeypatch):
    monkeypatch.setenv(policy.ENV_OPENROUTER_KEY, FAKE_OR)
    monkeypatch.setenv(policy.ENV_ASR_KEY, FAKE_ASR)


def _clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}


# ---------------------------------------------------------------- 删环境变量、子进程继承不到

def test_变量名跟policy一致():
    assert env_keys.KEY_NAMES == (policy.ENV_OPENROUTER_KEY, policy.ENV_ASR_KEY)


def test_读出钥匙后_环境变量里没有了(keys_in_env):
    keys = env_keys.take()
    assert [n for n in NAMES if n in os.environ] == []
    assert [n for n in NAMES if n.encode() in os.environb] == []
    got = keys.env()
    ok = got[policy.ENV_OPENROUTER_KEY] == FAKE_OR and got[policy.ENV_ASR_KEY] == FAKE_ASR
    assert ok, "内存里的钥匙跟环境变量里的不一样"


def test_删掉以后_真实子进程的环境里没有钥匙(keys_in_env, tmp_path):
    # 先确认测试本身有效：删之前子进程看得到
    before = subprocess.run(["/usr/bin/env"], capture_output=True, text=True, timeout=30).stdout
    assert len(_in_env_dump(before)) == 4
    env_keys.take()
    out = subprocess.run(["/usr/bin/env"], capture_output=True, text=True, timeout=30).stdout
    assert _in_env_dump(out) == []
    out = subprocess.run([sys.executable, "-c", "import os; print('\\n'.join(f'{k}={v}' for k, v in os.environ.items()))"],
                         capture_output=True, text=True, timeout=30).stdout
    assert out.strip() and _in_env_dump(out) == []
    path = tmp_path / "system.txt"
    assert os.system(f"/usr/bin/env > {shlex.quote(str(path))}") == 0
    out = path.read_text("utf-8")
    assert out.strip() and _in_env_dump(out) == []
    path = tmp_path / "spawn.txt"
    pid = os.posix_spawn("/bin/sh", ["/bin/sh", "-c", f"/usr/bin/env > {shlex.quote(str(path))}"], os.environ)
    assert os.waitpid(pid, 0)[1] == 0
    out = path.read_text("utf-8")
    assert out.strip() and _in_env_dump(out) == []


def test_调用方给了env字典_从它读_也从它删_os环境变量一律删(keys_in_env):
    env = {policy.ENV_OPENROUTER_KEY: "or-other-fake", "SPARK_CLOUD_MODEL": "m"}
    keys = env_keys.take(env)
    assert keys.env()[policy.ENV_OPENROUTER_KEY] == "or-other-fake"
    assert keys.env()[policy.ENV_ASR_KEY] == ""
    assert env == {"SPARK_CLOUD_MODEL": "m"}
    assert [n for n in NAMES if n in os.environ] == []


def test_入口在读配置之前就删了环境变量(keys_in_env, monkeypatch, tmp_path):
    seen = []

    def fake_load(*a, **k):
        seen.append([n for n in NAMES if n in os.environ])
        raise config.ConfigError("停在这里")

    monkeypatch.setattr(config, "load", fake_load)
    assert main(["worker", "--data-root", str(tmp_path), "--once"]) == 2
    assert seen == [[]]


def test_worker从头到尾_起子进程时环境变量里都没有钥匙(tmp_path):
    """真的起一个 worker 进程：审计钩子记下每一次起子进程（fork、exec、posix_spawn、system、Popen），
    那一刻环境变量里有没有钥匙。跑完一轮再起一个子进程打印环境。"""
    root = tmp_path / "data"
    root.mkdir()
    code = r"""
import json, os, subprocess, sys
NAMES = sys.argv[2:4]
bad, events = [], []
def hook(event, args):
    if event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.fork", "os.spawn",
                 "os.forkpty"):
        events.append(event)
        if any(n in os.environ for n in NAMES) or any(n.encode() in os.environb for n in NAMES):
            bad.append(event)
sys.addaudithook(hook)
from cloud.__main__ import main
from cloud.worker import scheduler, spend
def _no_usage(req, timeout):
    raise OSError("测试子进程不查用量")
spend._open = _no_usage
real_run_once = scheduler.Worker.run_once
during = []
def run_once(self, **kw):
    # 替身：一轮里起一个真实子进程（代替 ffmpeg、yt-dlp），看它此刻的环境
    during.append(subprocess.run(["/usr/bin/env"], capture_output=True, text=True).stdout)
    return real_run_once(self, **kw)
scheduler.Worker.run_once = run_once
rc = main(["worker", "--data-root", sys.argv[1], "--once", "--model", "m"])
main_events = len(events)
child = subprocess.run(["/usr/bin/env"], capture_output=True, text=True).stdout
print(json.dumps({"rc": rc, "bad": bad, "events": len(events), "main_events": main_events,
                  "during": len(during), "during_has": [n for d in during for n in NAMES if n in d],
                  "child_has": [n for n in NAMES if n in child]}))
"""
    env = _clean_env()
    env.update({policy.ENV_OPENROUTER_KEY: FAKE_OR, policy.ENV_ASR_KEY: FAKE_ASR})
    env = offline_child_env(env)
    r = subprocess.run([sys.executable, "-c", code, str(root), *NAMES], cwd=str(ROOT), env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and _leaks(r.stderr) == [], f"worker 进程出错（{len(r.stderr)} 字的标准错误）"
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["rc"] == 0
    assert got["bad"] == [] and got["main_events"] >= 1 and got["during"] == 1
    assert got["during_has"] == []
    assert got["child_has"] == []
    assert _leaks(r.stdout) == []


def test_直接调run_没给keys_也会先读出并删掉(keys_in_env, tmp_path, monkeypatch):
    monkeypatch.setattr(worker_main.signal, "signal", lambda *a: None)
    root = tmp_path / "data"
    root.mkdir()
    cfg = config.load(type("A", (), {"data_root": str(root), "model": "m"})(), {})
    assert worker_main.run(type("A", (), {"once": True})(), cfg, None, install_signals=False) == 0
    assert [n for n in NAMES if n in os.environ] == []


# ---------------------------------------------------------------- prctl

class FakeLibc:
    def __init__(self, rc=0):
        self.rc = rc
        self.calls = []

    def prctl(self, *args):
        self.calls.append(args)
        return self.rc


def test_非Linux_什么都不做():
    def never():
        raise AssertionError("非 Linux 不该去拿 libc")
    logs = []
    assert env_keys.disable_dumping(logs.append, platform="darwin", load_libc=never) is None
    assert logs == []


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="在 Linux 上会真的调 prctl")
def test_非Linux_真调一次_空操作():
    assert env_keys.disable_dumping() is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="只在 Linux 上")
def test_Linux_真调一次_成功():
    assert env_keys.disable_dumping() is True


def test_Linux分支_传对了参数():
    libc = FakeLibc(0)
    logs = []
    assert env_keys.disable_dumping(logs.append, platform="linux", load_libc=lambda: libc) is True
    assert libc.calls == [(4, 0, 0, 0, 0)] and env_keys.PR_SET_DUMPABLE == 4
    assert logs == []


@pytest.mark.parametrize("make", [
    lambda: FakeLibc(-1),
    lambda: (_ for _ in ()).throw(OSError("libc 不在 /secret/path")),
    lambda: object(),   # 没有 prctl
])
def test_Linux分支_调用失败_只记一行日志_不抛(make):
    logs = []
    assert env_keys.disable_dumping(logs.append, platform="linux", load_libc=make) is False
    assert len(logs) == 1 and "/secret" not in logs[0] and "OSError" not in logs[0]


def test_prctl失败_worker照常启动(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(env_keys, "_current_platform", lambda: "linux")
    monkeypatch.setattr(env_keys, "_load_libc", lambda: FakeLibc(-1))
    monkeypatch.setattr(worker_main.signal, "signal", lambda *a: None)
    root = tmp_path / "data"
    root.mkdir()
    env = {policy.ENV_OPENROUTER_KEY: FAKE_OR}
    assert main(["worker", "--data-root", str(root), "--once", "--model", "m"], env=env) == 0
    err = capsys.readouterr().err
    assert err.count("没能关掉进程转储") == 1 and _leaks(err) == []


# ---------------------------------------------------------------- 不进 repr、报错、日志

def test_钥匙不进repr_str_不能pickle_不能改():
    keys = env_keys.WorkerKeys(openrouter=FAKE_OR, asr=FAKE_ASR)
    shown = [repr(keys), str(keys), f"{keys}", f"{keys!r}", "%s %r" % (keys, keys), repr([keys]), repr({"k": keys})]
    assert _leaks("\n".join(shown)) == []
    assert "已配" in repr(keys) and "没配" in repr(env_keys.WorkerKeys())
    assert not hasattr(keys, "__dict__")
    with pytest.raises(TypeError) as e:
        pickle.dumps(keys)
    assert _leaks(str(e.value)) == []
    with pytest.raises(AttributeError):
        keys._openrouter = "x"


def test_组出来的配置和报错里没有钥匙(tmp_path):
    keys = env_keys.WorkerKeys(openrouter=FAKE_OR, asr=FAKE_ASR)
    cfg = config.load(type("A", (), {"data_root": str(tmp_path), "model": "m"})(), {})
    args = type("A", (), {"asr_api_base": "https://asr.example.com/v1", "asr_model": "w"})()
    st = worker_main.settings(cfg, args, {}, keys=keys)
    # 转写配置一律忽略（2026-12-03 改）：转写钥匙不进处理配置
    assert st.policy.model.api_key == FAKE_OR and st.policy.asr == policy.ASR_OFF
    assert _leaks(repr(st) + repr(st.policy)) == []
    bad = env_keys.WorkerKeys(openrouter=FAKE_OR + "\nX", asr="")
    with pytest.raises(policy.PolicyError) as e:
        worker_main.settings(cfg, None, {}, keys=bad)
    assert _leaks(str(e.value) + repr(e.value)) == []


def test_worker配置有误时_报错里没有钥匙(tmp_path, capsys):
    root = tmp_path / "data"
    root.mkdir()
    env = {policy.ENV_OPENROUTER_KEY: FAKE_OR + "\x01", policy.ENV_ASR_KEY: FAKE_ASR}
    assert main(["worker", "--data-root", str(root), "--once", "--model", "m",
                 "--asr-api-base", "https://127.0.0.1/v1", "--asr-model", "w"], env=env) == 2
    cap = capsys.readouterr()
    assert _leaks(cap.err + cap.out) == []
