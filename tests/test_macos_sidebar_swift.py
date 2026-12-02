"""Mac 客户端第 2a 批纯逻辑 Swift 单元测试：
- SparkServer.resolvePort / resolveRepo（SPARK_PORT、SPARK_REPO 优先级与兜底）
- SidebarLogic.migrateFixedOrder（只读迁移旧 order.series/track/summit，已有新值不覆盖）
- SidebarLogic.frequentSources / recordOpen（常看 30 天窗口、排除已固定、次数与最近时间排序、最多 5 条、空态）
- SidebarLogic.decodeShelfOrder（书架 6 项顺序与容错）
"""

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
    let env: [String: String]?
    let bundleRepo: String?
    let home: String?
    let existing: String?
    let legacy: [String]?
    let stats: [String: [Double]]?
    let fixed: [String]?
    let available: [String]?
    let now: Double?
    let limit: Int?
    let rel: String?
    let shelfJson: String?
    let serverState: String?
    let jobs: Int?
    let syncs: [String]?
    let phoneOk: Bool?
    let phoneError: String?
    let transcribeCount: Int?
}

func run(_ req: Req) -> Any {
    switch req.op {
    case "resolvePort":
        return SparkServer.resolvePort(env: req.env ?? [:])
    case "resolveRepo":
        return SparkServer.resolveRepo(
            env: req.env ?? [:],
            bundleRepo: req.bundleRepo,
            home: req.home ?? "/Users/test"
        )
    case "decodeFixed":
        return SidebarLogic.decodeStringList(req.existing)
    case "frequent":
        return SidebarLogic.frequentSources(
            stats: req.stats ?? [:],
            fixedRels: Set(req.fixed ?? []),
            availableRels: Set(req.available ?? []),
            now: req.now ?? 0,
            limit: req.limit ?? 5
        )
    case "recordOpen":
        return SidebarLogic.recordOpen(
            rel: req.rel ?? "",
            stats: req.stats ?? [:],
            now: req.now ?? 0
        )
    case "decodeShelf":
        return SidebarLogic.decodeShelfOrder(req.shelfJson).map(\.rawValue)
    case "statusDock":
        let st: SparkServer.State
        switch req.serverState ?? "running" {
        case "failed": st = .failed("启动失败")
        case "starting": st = .starting
        default: st = .running
        }
        var act = SparkServer.Activity()
        act.jobs = req.jobs ?? 0
        act.syncs = req.syncs
        if let ok = req.phoneOk {
            var p = SparkServer.Phone()
            p.device = "iPhone"
            p.ok = ok
            p.error = req.phoneError ?? ""
            act.phone = p
        }
        let s = StatusDockSummary.build(state: st, activity: act, transcribeCount: req.transcribeCount ?? 0, port: 8771)
        return [
            "tone": s.tone.rawValue,
            "title": s.title,
            "subtitle": s.subtitle,
            "isErrorSubtitle": s.isErrorSubtitle,
            "serverBadge": s.serverBadge,
            "phoneDetail": s.phoneDetail,
            "githubDetail": s.githubDetail,
            "githubSyncing": s.githubSyncing,
            "githubPausing": s.githubPausing,
        ]
    default:
        return ["error": "unknown op"]
    }
}

let data = FileHandle.standardInput.readDataToEndOfFile()
let req = try JSONDecoder().decode(Req.self, from: data)
let out = run(req)
let outData = try JSONSerialization.data(withJSONObject: out, options: [.fragmentsAllowed])
FileHandle.standardOutput.write(outData)
"""


def _build_probe() -> str:
    sources = [
        os.path.join(MAC_SRC, "SparkServer.swift"),
        os.path.join(MAC_SRC, "SidebarLogic.swift"),
    ]
    h = hashlib.sha1()
    for p in sources:
        with open(p, "rb") as f:
            h.update(f.read())
        h.update(b"\0")
    h.update(_MAIN_SWIFT.encode("utf-8"))
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"macos-b2a-{h.hexdigest()[:16]}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_mac_", dir=_CACHE)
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
        r = subprocess.run([exe], input=json.dumps(payload, ensure_ascii=False),
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    return call


@needs_swiftc
@pytest.mark.parametrize("env, expected", [
    ({}, 8760),
    ({"SPARK_PORT": "8771"}, 8771),
    ({"SPARK_PORT": " 8772 "}, 8772),
    ({"SPARK_PORT": ""}, 8760),
    ({"SPARK_PORT": "abc"}, 8760),
    ({"SPARK_PORT": "0"}, 8760),
    ({"SPARK_PORT": "70000"}, 8760),
])
def test_spark_port_环境变量解析(probe, env, expected):
    assert probe({"op": "resolvePort", "env": env}) == expected


@needs_swiftc
def test_spark_repo_环境变量优先于bundle与默认路径(probe):
    assert probe({
        "op": "resolveRepo",
        "env": {"SPARK_REPO": "/tmp/wt-b2a"},
        "bundleRepo": "/Users/x/bundle-repo",
        "home": "/Users/x",
    }) == "/tmp/wt-b2a"
    assert probe({
        "op": "resolveRepo",
        "env": {"SPARK_REPO": "   "},
        "bundleRepo": "/Users/x/bundle-repo",
        "home": "/Users/x",
    }) == "/Users/x/bundle-repo"
    assert probe({
        "op": "resolveRepo",
        "env": {},
        "bundleRepo": None,
        "home": "/Users/x",
    }) == "/Users/x/Developer/spark"


@needs_swiftc
def test_固定区首次启动为空且不读旧排序键(probe):
    assert probe({"op": "decodeFixed", "existing": None}) == []
    assert probe({"op": "decodeFixed", "existing": json.dumps(["播客/A", "播客/A", "", "会议/GTC 2026"])}) == [
        "播客/A", "会议/GTC 2026"
    ]
    model_src = open(os.path.join(MAC_SRC, "Model.swift"), encoding="utf-8").read()
    for old_key in ('"order.series"', '"order.track"', '"order.summit"'):
        assert old_key not in model_src


@needs_swiftc
def test_常看_30天窗口_排除固定_次数与最近时间排序_最多5条_空态(probe):
    now = 1_800_000_000.0
    day = 86400.0
    stats = {
        "old": [now - 31 * day, now - 40 * day],                      # 30 天前，不算
        "fixed_top": [now - 10, now - 20, now - 30, now - 40],        # 已固定，不出现
        "gone": [now - 10, now - 20, now - 30],                       # 不在 available 里，不出现
        "a": [now - 2 * day, now - 1 * day, now - 100],               # 3 次
        "b": [now - 5 * day, now - 50],                               # 2 次，最新 -50
        "c": [now - 3 * day, now - 200],                              # 2 次，最新 -200（排在 b 后）
        "d": [now - 10],                                              # 1 次，最新 -10
        "e": [now - 20],                                              # 1 次，最新 -20
        "f": [now - 30],                                              # 1 次，最新 -30（第 6 个被截断）
    }
    available = ["old", "fixed_top", "a", "b", "c", "d", "e", "f"]
    got = probe({
        "op": "frequent",
        "stats": stats,
        "fixed": ["fixed_top"],
        "available": available,
        "now": now,
        "limit": 5,
    })
    assert got == ["a", "b", "c", "d", "e"]

    # 一个都没有时返回空列表（界面不显示整个区块）
    empty = probe({
        "op": "frequent",
        "stats": {"old": [now - 35 * day], "fixed_top": [now - 10]},
        "fixed": ["fixed_top"],
        "available": available,
        "now": now,
    })
    assert empty == []


@needs_swiftc
def test_记录来源打开_自动清理超过30天记录(probe):
    now = 1_800_000_000.0
    day = 86400.0
    out = probe({
        "op": "recordOpen",
        "rel": "播客/A",
        "stats": {
            "播客/A": [now - 35 * day, now - 5 * day],
            "播客/B": [now - 31 * day],
        },
        "now": now,
    })
    assert out == {"播客/A": [now - 5 * day, now]}


@needs_swiftc
def test_书架顺序编解码_保留自定义并补齐缺失项(probe):
    assert probe({"op": "decodeShelf", "shelfJson": None}) == [
        "series", "track", "summit", "clips", "papers", "reports"
    ]
    assert probe({
        "op": "decodeShelf",
        "shelfJson": json.dumps(["clips", "series", "invalid", "clips"]),
    }) == ["clips", "series", "track", "summit", "papers", "reports"]


@needs_swiftc
def test_状态胶囊_四种状态摘要推导(probe):
    ok = probe({"op": "statusDock", "serverState": "running", "jobs": 0, "transcribeCount": 3})
    assert ok["tone"] == "ok" and ok["title"] == "本机服务运行中"
    assert "3 条等转写" in ok["subtitle"] and ok["serverBadge"] == "运行中" and not ok["githubSyncing"]

    fail = probe({"op": "statusDock", "serverState": "failed"})
    assert fail["tone"] == "error" and fail["title"] == "本机服务未启动"
    assert fail["isErrorSubtitle"] is True and fail["serverBadge"] == "未启动"

    gh = probe({"op": "statusDock", "serverState": "running", "syncs": ["推到 GitHub（第 2/7 批）"]})
    assert gh["tone"] == "warn" and gh["githubSyncing"] is True and not gh["githubPausing"]
    assert "第 2/7 批" in gh["subtitle"] and "第 2/7 批" in gh["githubDetail"]

    phone_err = probe({"op": "statusDock", "serverState": "running", "phoneOk": False, "phoneError": "设备未解锁"})
    assert phone_err["tone"] == "error" and phone_err["isErrorSubtitle"] is True
    assert "设备未解锁" in phone_err["phoneDetail"] and "设备未解锁" in phone_err["subtitle"]
