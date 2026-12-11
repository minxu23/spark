"""Mac 客户端第 5b 批纯逻辑 Swift 单元测试：原生转写队列（TranscribeLogic）。编译真实源文件，不连服务。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
MAC_SRC = os.path.join(ROOT, "apps", "macos", "Sources", "Spark")
_CACHE = os.path.join(tempfile.gettempdir(), "spark_macos_probe_cache")
_REQUIRE_SWIFT = os.environ.get("SPARK_REQUIRE_SWIFT") == "1"

needs_swiftc = pytest.mark.skipif(not _REQUIRE_SWIFT and not shutil.which("swiftc"), reason="没有 swiftc")

_MAIN_SWIFT = r"""
import Foundation

struct Req: Decodable {
    let op: String
    let seconds: Int?
    let unknown: Int?
    let queue: String?
    let task: String?
    let running: Bool?
    let speech: Bool?
    let summary: Bool?
}

func decode<T: Decodable>(_ s: String?) -> T? { s.flatMap { try? JSONDecoder().decode(T.self, from: Data($0.utf8)) } }

func run(_ r: Req) -> Any {
    switch r.op {
    case "duration": return TranscribeLogic.duration(r.seconds ?? 0)
    case "total": return TranscribeLogic.totalDuration(seconds: r.seconds ?? 0, unknown: r.unknown ?? 0)
    case "spec":
        let e = TranscribeQueue.Entry(rel: "播客/A", source: "A", kind: "series", entry_id: "e", title: "t", seconds: 1,
                                      speech: r.speech ?? false, summary: r.summary ?? false)
        return TranscribeLogic.spec(e)
    case "action":
        let q: TranscribeQueue? = decode(r.queue)
        let t: TranscribeTask? = decode(r.task)
        switch TranscribeLogic.action(queue: q, task: t, serverRunning: r.running ?? true) {
        case .start: return "start"
        case .running: return "running"
        case .paused: return "paused"
        case .stopping: return "stopping"
        case .disabled(let why): return "disabled:" + why
        }
    case "line":
        let t: TranscribeTask? = decode(r.task)
        return TranscribeLogic.taskLine(t) ?? NSNull()
    case "fraction":
        let t: TranscribeTask? = decode(r.task)
        return TranscribeLogic.fraction(t) ?? NSNull()
    case "decode":
        let q: TranscribeQueue? = decode(r.queue)
        return ["ok": q != nil, "items": q?.items?.count ?? -1, "ready": q?.asr?.ready ?? NSNull()] as [String: Any]
    default: return ["error": "unknown op"]
    }
}

let data = FileHandle.standardInput.readDataToEndOfFile()
let req = try JSONDecoder().decode(Req.self, from: data)
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: run(req), options: [.fragmentsAllowed]))
"""


def _build_probe() -> str:
    sources = [os.path.join(MAC_SRC, "TranscribeLogic.swift")]
    h = hashlib.sha1()
    for p in sources:
        with open(p, "rb") as f:
            h.update(f.read())
        h.update(b"\0")
    h.update(_MAIN_SWIFT.encode("utf-8"))
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"macos-b5-{h.hexdigest()[:16]}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_mac_b5_", dir=_CACHE)
        mp = os.path.join(work, "main.swift")
        with open(mp, "w", encoding="utf-8") as f:
            f.write(_MAIN_SWIFT)
        tmp_exe = os.path.join(work, "probe")
        r = subprocess.run(["swiftc", "-O", "-o", tmp_exe, *sources, mp], capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        os.replace(tmp_exe, exe)
        shutil.rmtree(work, ignore_errors=True)
    return exe


@pytest.fixture(scope="module")
def probe():
    exe = _build_probe()

    def call(payload: dict):
        r = subprocess.run([exe], input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    return call


def Q(count=2, ready=True, job=None, items=True):
    d = {"count": count, "seconds": 5400, "unknown": 0, "text": "", "job_id": job}
    if items:
        d |= {"items": [{"rel": "播客/A", "source": "A", "kind": "series", "entry_id": "e", "title": "t",
                         "seconds": 60, "speech": True, "summary": True}] * count,
              "truncated": False, "asr": {"ready": ready, "label": "语音识别服务" if ready else "", "problem": "" if ready else "没有配置语音识别"}}
    return json.dumps(d, ensure_ascii=False)


def T(done=False, cur=None, total=None, stop=None, error=None, paused=None, stage="running"):
    p = {"stage": stage, "current": cur, "total": total, "done": done, "error": error, "stop_requested": stop,
         "paused": paused}
    return json.dumps({"id": "j1", "done": done, "progress": {k: v for k, v in p.items() if v is not None}})


@needs_swiftc
def test_转写队列_时长说法(probe):
    assert probe({"op": "duration", "seconds": 7200}) == "2.0 小时"
    assert probe({"op": "duration", "seconds": 2700}) == "45 分钟"
    assert probe({"op": "duration", "seconds": 30}) == "不到 1 分钟"
    assert probe({"op": "duration", "seconds": 0}) == "时长未知"
    assert probe({"op": "total", "seconds": 5400, "unknown": 2}) == "1.5 小时（2 条未知）"
    assert probe({"op": "total", "seconds": 0, "unknown": 3}) == "时长未知"
    assert probe({"op": "total", "seconds": 0, "unknown": 0}) == "0 分钟"


@needs_swiftc
def test_转写队列_产出规格(probe):
    assert probe({"op": "spec", "summary": True, "speech": True}) == "小结 + 整理稿"
    assert probe({"op": "spec", "summary": True, "speech": False}) == "小结"
    assert probe({"op": "spec", "summary": False, "speech": True}) == "整理稿"
    assert probe({"op": "spec", "summary": False, "speech": False}) == "只转写"


@needs_swiftc
def test_转写队列_主按钮(probe):
    assert probe({"op": "action", "queue": Q()}) == "start"
    assert probe({"op": "action", "queue": Q(ready=False)}) == "disabled:语音识别没有配置好"
    assert probe({"op": "action", "queue": Q(count=0)}) == "disabled:没有等转写的条目"
    assert probe({"op": "action", "queue": Q(), "running": False}) == "disabled:本机服务没有启动"
    assert probe({"op": "action", "queue": None}) == "disabled:正在读取"
    assert probe({"op": "action", "queue": Q(), "task": T()}) == "running"
    assert probe({"op": "action", "queue": Q(), "task": T(paused=True)}) == "paused"
    assert probe({"op": "action", "queue": Q(), "task": T(paused=True, stop=True)}) == "stopping"
    assert probe({"op": "action", "queue": Q(), "task": T(stop=True)}) == "stopping"
    assert probe({"op": "action", "queue": Q(), "task": T(done=True)}) == "start"


@needs_swiftc
def test_转写队列_批次进度的说法和比例(probe):
    assert probe({"op": "line", "task": None}) is None
    assert probe({"op": "line", "task": T()}) == "正在准备这一批"
    assert probe({"op": "line", "task": T(cur=3, total=10)}) == "正在转写第 3 / 10 条"
    assert probe({"op": "line", "task": T(cur=0, total=10)}) == "正在转写第 1 / 10 条"
    assert probe({"op": "line", "task": T(stop=True)}) == "正在停止：当前这一条做完后停"
    assert probe({"op": "line", "task": T(paused=True, cur=2, total=5)}) == "正在暂停：当前这一条做完后停下"
    assert probe({"op": "line", "task": T(paused=True, stage="paused")}) == "已暂停，点「续跑」接着做"
    assert probe({"op": "line", "task": T(done=True)}) == "这一批转写完了"
    assert probe({"op": "line", "task": T(done=True, stop=True)}) == "这一批已停止"
    assert probe({"op": "line", "task": T(done=True, error="识别服务连不上")}) == "这一批没成功：识别服务连不上"
    # current 是「正在做第几条」：第 5 条正在做，做完 4 条
    assert probe({"op": "fraction", "task": T(cur=5, total=10)}) == 0.4
    assert probe({"op": "fraction", "task": T(cur=2, total=4)}) == 0.25
    # 第 1 条正在做（含只有 1 条）：还没做完任何一条，不画满，给不定进度条
    assert probe({"op": "fraction", "task": T(cur=1, total=1)} ) is None
    assert probe({"op": "fraction", "task": T(cur=1, total=4)}) is None
    assert probe({"op": "fraction", "task": T(cur=4, total=4, stage="done")}) == 1
    assert probe({"op": "fraction", "task": T()}) is None


@needs_swiftc
def test_转写队列_老服务没有明细也能解析(probe):
    assert probe({"op": "decode", "queue": Q(items=False)}) == {"ok": True, "items": -1, "ready": None}
    assert probe({"op": "decode", "queue": Q()}) == {"ok": True, "items": 2, "ready": True}
