"""Mac 客户端第 3 批纯逻辑 Swift 单元测试：目录页（DirectoryLogic）和 ⌘K（PaletteLogic）。

编译真实源文件 DirectoryLogic.swift、PaletteLogic.swift，不碰 UserDefaults、不连服务、不读真实数据。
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
    let sources: [SourceInfo]?
    let kind: String?
    let search: String?
    let sort: String?
    let filter: String?
    let unreadOnly: Bool?
    let stats: [String: [Double]]?
    let available: [String]?
    let fixed: [String]?
    let frequent: [String]?
    let index: Int?
    let step: Int?
    let count: Int?
    let name: String?
    let n: Int?
}

func query(_ r: Req) -> DirectoryQuery {
    DirectoryQuery(search: r.search ?? "", sort: DirectorySort(rawValue: r.sort ?? "latest") ?? .latest,
                   filter: r.filter, unreadOnly: r.unreadOnly ?? false)
}

func names(_ s: [SourceInfo]) -> [String] { s.map(\.name) }

func run(_ r: Req) -> Any {
    let src = r.sources ?? []
    let kind = r.kind ?? "series"
    switch r.op {
    case "visible":
        return names(DirectoryLogic.visible(src, kind: kind, query: query(r)))
    case "options":
        return DirectoryLogic.filterOptions(src, kind: kind).map { [$0.0, String($0.1)] }
    case "years":
        return DirectoryLogic.yearGroups(DirectoryLogic.visible(src, kind: "summit", query: query(r))).map {
            ["title": $0.title, "names": names($0.sources)] as [String: Any]
        }
    case "subtitle":
        return src.map { DirectoryLogic.subtitle($0, kind: kind) }
    case "perf":
        // 200 个假来源：输入搜索词后算出要显示的卡片，量 100 次取最慢一次（毫秒）
        var fake: [SourceInfo] = []
        for i in 0..<(r.n ?? 200) {
            fake.append(SourceInfo(rel: "播客/节目\(i)", name: i % 3 == 0 ? "AI Podcast \(i)" : "节目 \(i)", kind: "series",
                                   count: i, latest: Double(i), unread: i % 5, category: i % 2 == 0 ? "科技" : "商业",
                                   source_type: "youtube", year: nil, cover: i % 2 == 0))
        }
        var worst = 0.0
        var shown = 0
        for _ in 0..<100 {
            let t0 = DispatchTime.now().uptimeNanoseconds
            shown = DirectoryLogic.visible(fake, kind: "series", query: DirectoryQuery(search: "ai", sort: .unread)).count
            let ms = Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000
            worst = max(worst, ms)
        }
        return ["worst_ms": worst, "shown": shown]
    case "recent":
        return PaletteLogic.recentRels(stats: r.stats ?? [:], available: Set(r.available ?? []))
    case "empty":
        let shelf = [PaletteEntry(title: "播客", subtitle: "书架", symbol: "", target: .place("dir:series"))]
        return PaletteLogic.emptySections(sources: src, stats: r.stats ?? [:], fixed: r.fixed ?? [],
                                          frequent: r.frequent ?? [], shelf: shelf).map {
            ["title": $0.title, "entries": $0.entries.map(\.title)] as [String: Any]
        }
    case "search":
        let places = [PaletteEntry(title: "稍后再读", subtitle: "阅读", symbol: "", target: .place("later")),
                      PaletteEntry(title: "播客", subtitle: "书架", symbol: "", target: .place("dir:series"))]
        let tools = [PaletteEntry(title: "播客订阅", subtitle: "工作台", symbol: "", target: .tool("podcast")),
                     PaletteEntry(title: "转写队列", subtitle: "工作台", symbol: "", target: .tool("transcribe"))]
        return PaletteLogic.searchSections(query: r.search ?? "", sources: src, places: places, tools: tools, articles: []).map {
            ["title": $0.title, "entries": $0.entries.map(\.title)] as [String: Any]
        }
    case "move":
        return PaletteLogic.move(r.index, by: r.step ?? 1, count: r.count ?? 0) ?? -1
    case "query":
        return QueryText.path("read/api/search", [("q", r.search ?? "")])
    case "score":
        return PaletteLogic.score(r.name ?? "", r.search ?? "") ?? -1
    default:
        return ["error": "unknown op"]
    }
}

let data = FileHandle.standardInput.readDataToEndOfFile()
let req = try JSONDecoder().decode(Req.self, from: data)
let out = run(req)
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: out, options: [.fragmentsAllowed]))
"""


def _build_probe() -> str:
    sources = [os.path.join(MAC_SRC, "DirectoryLogic.swift"), os.path.join(MAC_SRC, "PaletteLogic.swift")]
    h = hashlib.sha1()
    for p in sources:
        with open(p, "rb") as f:
            h.update(f.read())
        h.update(b"\0")
    h.update(_MAIN_SWIFT.encode("utf-8"))
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"macos-b3-{h.hexdigest()[:16]}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_mac_b3_", dir=_CACHE)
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


def S(name, kind="series", *, count=1, latest=0.0, unread=0, category="", source_type="", year=None, cover=None, rel=None):
    d = {"rel": rel or f"{ {'series': '播客', 'track': '信息', 'summit': '会议', 'other': '播客'}[kind]}/{name}", "name": name,
         "kind": kind, "count": count, "latest": latest, "unread": unread, "category": category,
         "source_type": source_type, "year": year}
    if cover is not None:
        d["cover"] = cover
    return d


SRC = [
    S("Lex Fridman", latest=30, unread=0, count=50, category="Podcast"),
    S("硅谷101", latest=50, unread=12, count=37, category="中文播客"),
    S("a16z Podcast", latest=40, unread=3, count=80, category="Podcast"),
    S("Others", kind="other", latest=10, unread=1, count=2),
    S("THE DECODER", kind="track", latest=20, unread=5, category="AI 新闻", source_type="rss"),
    S("机器之心", kind="track", latest=25, unread=0, source_type="rss"),
    S("simonwillison.net", kind="track", latest=5, unread=2, source_type="article"),
    S("GTC 2026", kind="summit", year=2026, latest=9, count=20),
    S("AI Engineer 2025", kind="summit", year=2025, latest=8, count=30),
    S("YC 2026", kind="summit", year=2026, latest=12, count=13),
    S("Mystery Summit", kind="summit", year=None, latest=1, count=4),
]


@needs_swiftc
def test_目录页_类别和四种排序(probe):
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "sort": "latest"}) == ["硅谷101", "a16z Podcast", "Lex Fridman", "Others"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "sort": "unread"}) == ["硅谷101", "a16z Podcast", "Others", "Lex Fridman"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "sort": "count"}) == ["a16z Podcast", "Lex Fridman", "硅谷101", "Others"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "sort": "name"})[0] == "a16z Podcast"
    assert probe({"op": "visible", "sources": SRC, "kind": "track"}) == ["机器之心", "THE DECODER", "simonwillison.net"]


@needs_swiftc
def test_目录页_按名称搜_不分大小写和全半角(probe):
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "search": "  A16Z "}) == ["a16z Podcast"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "search": "ａ１６ｚ"}) == ["a16z Podcast"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "search": "没有这个"}) == []


@needs_swiftc
def test_目录页_筛选项从数据汇总_未分类在最后(probe):
    assert probe({"op": "options", "sources": SRC, "kind": "series"}) == [["Podcast", "2"], ["中文播客", "1"], ["未分类", "1"]]
    # 信息：有分类按分类，没有分类按来源类型
    assert probe({"op": "options", "sources": SRC, "kind": "track"}) == [["AI 新闻", "1"], ["article", "1"], ["rss", "1"]]
    # 会议：按年份从新到旧，没有年份的在最后
    assert probe({"op": "options", "sources": SRC, "kind": "summit"}) == [["2026", "2"], ["2025", "1"], ["未分类", "1"]]


@needs_swiftc
def test_目录页_筛选和仅看有未读(probe):
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "filter": "Podcast"}) == ["a16z Podcast", "Lex Fridman"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "filter": "未分类"}) == ["Others"]
    assert probe({"op": "visible", "sources": SRC, "kind": "series", "unreadOnly": True}) == ["硅谷101", "a16z Podcast", "Others"]
    assert probe({"op": "visible", "sources": SRC, "kind": "track", "filter": "rss"}) == ["机器之心"]


@needs_swiftc
def test_目录页_会议按年份分组(probe):
    groups = probe({"op": "years", "sources": SRC, "sort": "latest"})
    assert [g["title"] for g in groups] == ["2026 年 — 2 场会议", "2025 年 — 1 场会议", "年份不明 — 1 场会议"]
    assert groups[0]["names"] == ["YC 2026", "GTC 2026"]


@needs_swiftc
def test_目录页_卡片次要信息(probe):
    assert probe({"op": "subtitle", "sources": [S("A", unread=12), S("B", unread=0)], "kind": "series"}) == ["12 篇未读", "已读完"]
    assert probe({"op": "subtitle", "sources": [S("C", kind="summit", count=20)], "kind": "summit"}) == ["20 篇"]


@needs_swiftc
def test_目录页_老服务没有cover字段也能解析(probe):
    # SRC 里没有 cover 键（第 3a 批之前的服务），能正常出结果
    assert probe({"op": "visible", "sources": [S("A")], "kind": "series"}) == ["A"]
    assert probe({"op": "visible", "sources": [S("A", cover=True)], "kind": "series"}) == ["A"]


@needs_swiftc
def test_目录页_200个来源搜索在100毫秒内(probe):
    r = probe({"op": "perf", "n": 200})
    assert r["shown"] > 0
    assert r["worst_ms"] < 100, r


@needs_swiftc
def test_快速跳转_最近访问_按最后打开时刻_只要还在的_最多5个(probe):
    stats = {"a": [1, 9], "b": [5], "gone": [100], "c": [7], "d": [2], "e": [3], "f": [4]}
    got = probe({"op": "recent", "stats": stats, "available": ["a", "b", "c", "d", "e", "f"]})
    assert got == ["a", "c", "b", "f", "e"]


@needs_swiftc
def test_快速跳转_空输入四组_没有的组不显示(probe):
    src = [S("Lex Fridman"), S("硅谷101"), S("a16z Podcast")]
    secs = probe({"op": "empty", "sources": src, "stats": {"播客/硅谷101": [10]},
                  "fixed": ["播客/Lex Fridman"], "frequent": ["播客/a16z Podcast"]})
    assert [s["title"] for s in secs] == ["最近访问", "固定", "常看", "书架"]
    assert secs[0]["entries"] == ["硅谷101"] and secs[1]["entries"] == ["Lex Fridman"]
    secs2 = probe({"op": "empty", "sources": src, "stats": {}, "fixed": [], "frequent": []})
    assert [s["title"] for s in secs2] == ["书架"]


@needs_swiftc
def test_快速跳转_按名称搜_来源书架工作台分组_开头匹配排前(probe):
    src = [S("Podcast Notes", latest=1), S("The Pod", latest=9), S("a16z Podcast", latest=5)]
    secs = probe({"op": "search", "sources": src, "search": "pod"})
    assert [s["title"] for s in secs] == ["播客 / 信息 / 会议"]
    # 开头匹配（Podcast Notes）> 词开头（The Pod、a16z Podcast 按最近更新）
    assert secs[0]["entries"] == ["Podcast Notes", "The Pod", "a16z Podcast"]
    secs = probe({"op": "search", "sources": src, "search": "播客"})
    assert [s["title"] for s in secs] == ["书架", "工作台"]
    assert secs[1]["entries"] == ["播客订阅"]
    assert probe({"op": "search", "sources": src, "search": "转写"})[0]["entries"] == ["转写队列"]


@needs_swiftc
def test_快速跳转_上下移动停在两端(probe):
    assert probe({"op": "move", "index": None, "step": 1, "count": 3}) == 0
    assert probe({"op": "move", "index": None, "step": -1, "count": 3}) == 2
    assert probe({"op": "move", "index": 2, "step": 1, "count": 3}) == 2
    assert probe({"op": "move", "index": 0, "step": -1, "count": 3}) == 0
    assert probe({"op": "move", "index": 0, "step": 1, "count": 0}) == -1


@needs_swiftc
def test_快速跳转_匹配打分(probe):
    assert probe({"op": "score", "name": "GTC", "search": "gtc"}) == 0
    assert probe({"op": "score", "name": "GTC 2026", "search": "gtc"}) == 1
    assert probe({"op": "score", "name": "NVIDIA GTC", "search": "gtc"}) == 2
    assert probe({"op": "score", "name": "abcgtc", "search": "gtc"}) == 3
    assert probe({"op": "score", "name": "abc", "search": "gtc"}) == -1


@needs_swiftc
def test_查询串_and和加号和中文都编码(probe):
    assert probe({"op": "query", "search": "C++"}) == "read/api/search?q=C%2B%2B"
    assert probe({"op": "query", "search": "a&b=c#d"}) == "read/api/search?q=a%26b%3Dc%23d"
    assert probe({"op": "query", "search": "硅谷 101"}) == "read/api/search?q=%E7%A1%85%E8%B0%B7%20101"
    assert probe({"op": "query", "search": "a-b_c.d~e"}) == "read/api/search?q=a-b_c.d~e"
