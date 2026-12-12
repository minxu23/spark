"""手机端「高质量摘要模型」（apps/mobile-ios/Spark/QualityModel.swift）：只在点「重写摘要」时用，失败退回逐条的模型。

swiftc 编 QualityModel.swift（只用 Foundation）：key 格式、pick 的取舍、run 的退回和取消。
静态检查：重写摘要走 QualityModel.run 且 rewrite: true；新收文章 enrich 不碰高质量模型；
设置页有「高质量摘要模型」并保存；高质量模型名只存 UserDefaults，不进钥匙串。
"""

import re

from swift_probe import build, decl, needs_swiftc, swift_src

MAIN = r'''
import Foundation
struct Boom: Error {}
final class Log: @unchecked Sendable { var calls: [String] = []; func add(_ m: String) { calls.append(m) } }
func trial(quality: String?, _ f: @escaping (String) async throws -> String) async -> [String: Any] {
    let log = Log()
    var result = ""
    var err = ""
    do { result = try await QualityModel.run(base: "base", quality: quality) { m in log.add(m); return try await f(m) } }
    catch is CancellationError { err = "cancel" }
    catch { err = "other" }
    return ["calls": log.calls, "result": result, "error": err]
}
let cases = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String]]
var out: [String: Any] = [:]
out["key"] = QualityModel.key("openai_compatible")
out["pick"] = cases.map { QualityModel.pick(quality: $0[0], base: $0[1]) as Any? ?? NSNull() }
out["none"] = await trial(quality: nil) { "ok-\($0)" }
out["ok"] = await trial(quality: "q") { "ok-\($0)" }
out["fallback"] = await trial(quality: "q") { m in if m == "q" { throw Boom() }; return "ok-\(m)" }
out["cancel"] = await trial(quality: "q") { m in if m == "q" { throw CancellationError() }; return "ok-\(m)" }
out["bothFail"] = await trial(quality: "q") { _ in throw Boom() }
// 任务已取消、高质量模型抛的是别的错（比如 URLError.cancelled）：不退回逐条的模型
let log2 = Log()
let t = Task { () -> String in
    while !Task.isCancelled { try? await Task.sleep(nanoseconds: 1_000_000) }
    return (try? await QualityModel.run(base: "base", quality: "q") { m in log2.add(m); if m == "q" { throw URLError(.cancelled) }; return "ok-\(m)" }) ?? "threw"
}
t.cancel()
let r2 = await t.value
out["cancelledTask"] = ["calls": log2.calls, "result": r2]
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''

PICKS = [
    ("", "base", None),
    ("  \n ", "base", None),
    ("base", "base", None),
    (" base ", "base", None),
    ("base", " base\n", None),
    ("  claude-opus-5-5 \n", "claude-sonnet-5-5", "claude-opus-5-5"),
    ("x", "", "x"),
]


def _out():
    return build("quality_model", ["Spark/QualityModel.swift"], MAIN).run([[q, b] for q, b, _ in PICKS])


@needs_swiftc
def test_key_and_pick():
    out = _out()
    assert out["key"] == "llm.quality.openai_compatible"
    for (q, b, want), got in zip(PICKS, out["pick"]):
        assert got == want, (q, b)


@needs_swiftc
def test_run_no_quality_calls_base_only():
    r = _out()["none"]
    assert r == {"calls": ["base"], "result": "ok-base", "error": ""}


@needs_swiftc
def test_run_quality_success_skips_base():
    r = _out()["ok"]
    assert r == {"calls": ["q"], "result": "ok-q", "error": ""}


@needs_swiftc
def test_run_failure_falls_back_to_base():
    r = _out()["fallback"]
    assert r == {"calls": ["q", "base"], "result": "ok-base", "error": ""}
    # 两个都失败：抛出的是退回那次（基础模型）的错
    b = _out()["bothFail"]
    assert b["calls"] == ["q", "base"] and b["error"] == "other"


@needs_swiftc
def test_run_cancellation_is_rethrown_without_fallback():
    r = _out()["cancel"]
    assert r["calls"] == ["q"] and r["error"] == "cancel" and r["result"] == ""


@needs_swiftc
def test_run_cancelled_task_does_not_fall_back():
    r = _out()["cancelledTask"]
    assert r == {"calls": ["q"], "result": "threw"}


def test_file_shape():
    src = swift_src("Spark/QualityModel.swift")
    assert src.count("import ") == 1 and "import Foundation" in src


def test_resummarize_uses_quality_run():
    src = swift_src("Spark/ReaderShell.swift")
    i = src.index("private func resummarize()")
    body = src[i:src.index("static func isLeadBlock", i)]
    assert "QualityModel.run(base: config.model, quality: quality)" in body
    assert "QualityModel.pick(quality: LLM.Config.storedQuality(config.provider), base: config.model)" in body
    assert "c.model = m" in body
    assert re.search(r"Clips\.summarize\([^)]*config: c,[^)]*rewrite: !first\)", body, re.S)
    # 文件里还没有摘要：第一次写，不用高质量模型、不提档
    assert "let first = Clips.lacksSummary(text)" in body
    assert "first ? nil : QualityModel.pick(" in body
    assert "config: config" not in body.split("QualityModel.run")[1].split("DocEdit")[0]


def test_new_clips_do_not_use_quality_model():
    clips = swift_src("Spark/Clips.swift")
    body = decl(clips, "func enrich(")
    assert len(body) > 200
    assert "QualityModel" not in body and "llm.quality" not in body
    assert "QualityModel" not in clips and "llm.quality" not in clips


def test_settings_view_has_quality_field_and_saves():
    src = swift_src("Spark/ModelSettingsView.swift")
    assert "高质量摘要模型" in src
    assert '"留空就用上面的模型"' in src
    assert "只在点「重写摘要」时用，文章和论文都算。调用失败时改用上面的模型。新收的、批量的照旧用上面的模型。" in src
    assert "quality: quality)" in src          # save 带上
    assert "quality = s.quality" in src       # load 读回


def test_quality_never_in_keychain():
    src = swift_src("Spark/LLM.swift")
    assert src.count("QualityModel.key(") >= 2
    assert "forKey: QualityModel.key(p.rawValue))" in src
    # SecItemAdd 的那段查询里没有 quality
    i = src.index("let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,\n                                    kSecAttrAccount as String: p.rawValue,\n                                    kSecAttrAccessible")
    seg = src[i:src.index("SecItemAdd", i) + 40]
    assert "quality" not in seg.lower()
    for line in src.splitlines():
        if "kSec" in line or "SecItem" in line:
            assert "quality" not in line.lower(), line


def test_没有摘要时菜单叫写摘要_判断同电脑():
    """文件里没有整行的「## 摘要」：菜单叫「写摘要」，点了不用高质量模型、不提档（电脑 clip_compose.lacks_summary 同规则）。"""
    src = swift_src("Spark/ReaderShell.swift")
    assert '(lacksSummary ? "写摘要" : "重写摘要")' in src
    assert "private var lacksSummary: Bool" in src
    clips = swift_src("Spark/Clips.swift")
    assert 'static func lacksSummary(_ text: String) -> Bool' in clips
    assert r'(?md)^## 摘要[ \t]*\r?$' in clips


LEVEL_MAIN = r'''
import Foundation
enum Clips {
    static let brief = 0, standard = 1, detailed = 2
    static let guideMinChars = 5000
%s
%s
}
let cases = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
out["levels"] = (cases["levels"] as! [[Any]]).map { c in
    Clips.summaryLevel(chars: c[0] as! Int, rewrite: c[1] as! Bool, paper: c[2] as! Bool)
}
out["lacks"] = (cases["texts"] as! [String]).map { Clips.lacksSummary($0) }
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


@needs_swiftc
def test_swift_summary_level和lacks_summary_数值同电脑():
    """手机 Clips.summaryLevel、lacksSummary 编出来跑，跟电脑 clip_compose.summary_level、lacks_summary 逐例对照（不只比文字）。"""
    from core import clip_compose as cc
    src = swift_src("Spark/Clips.swift")
    main = LEVEL_MAIN % (decl(src, "static func summaryLevel("), decl(src, "static func lacksSummary("))
    n = cc.GUIDE_MIN_CHARS
    levels = [[c, r, p] for c in (0, 1, n - 1, n, n + 1, 10 ** 6) for r in (False, True) for p in (False, True)]
    texts = ["---\n---\n\n# 题\n\n## 正文\n\n字\n", "# 题\n\n## 摘要\n\n一句话\n\n## 正文\n",
             "# 题\n\n## 摘要 \r\n\n一句话\n\n## 正文\n", "# 题\n\n#### 摘要解读\n\n## 正文\n", "", "## 摘要", "x ## 摘要\n",
             "## 摘要\t\n正文", "### 摘要\n"]
    got = build("summary_level", [], main).run({"levels": levels, "texts": texts})
    assert got["levels"] == [cc.summary_level(c, rewrite=r, paper=p) for c, r, p in levels]
    assert got["lacks"] == [cc.lacks_summary(t) for t in texts]


def test_mac_菜单名随状态变_写摘要或重写摘要():
    """Mac 条目菜单、保险箱菜单和确认框按钮都走 ArticleMenuLogic.resummarizeTitle，不再写死「重写摘要」。"""
    import os
    mac = os.path.join(os.path.dirname(__file__), "..", "apps", "macos", "Sources", "Spark")

    def read(n):
        with open(os.path.join(mac, n), encoding="utf-8") as f:
            return f.read()
    logic = read("ArticleMenuLogic.swift")
    assert 'lacksSummary == true ? "写摘要" : "重写摘要"' in logic
    assert 'Button(ArticleMenuLogic.resummarizeTitle(lacksSummary: item.lacksSummary))' in read("Views.swift")
    assert 'Button("重写摘要")' not in read("Views.swift")
    vault = read("VaultView.swift")
    assert 'ArticleMenuLogic.resummarizeTitle(lacksSummary: entry.lacks_summary) + "…"' in vault
    assert 'ArticleMenuLogic.vaultConfirmTitle(action: confirmModel' in vault and 'Button("重写摘要…")' not in vault
    assert "var lacksSummary: Bool?" in read("Model.swift") and "var lacks_summary: Bool?" in read("VaultModel.swift")
