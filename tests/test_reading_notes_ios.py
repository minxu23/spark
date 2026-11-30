"""手机读书笔记（apps/mobile-ios/Spark/ReadingNotes.swift 的 ReadingNote.scope、load）和电脑 core/annotations.reading_note
找划线的范围一样：「## 正文」前面有「## 摘要」的，摘要里的划线也算，归在「摘要」名下。
用例表在 tests/test_annotations.py（READING_CASES）。load 连同它用到的 DocEdit.noteDefs、reflection、reflectionRange
原样抽出来，补上 ClipMeta、Markdown.inline 的最小实现，用 swiftc 编出来跑。"""

import json
import os
import shutil
import subprocess

import pytest

from core import annotations as an
from tests.test_annotations import READING_CASES

IOS = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark")


def _read(name):
    with open(os.path.join(IOS, name), encoding="utf-8") as f:
        return f.read()


def _chunk(src: str, start: str) -> str:
    """从 start 开始、到它的第一个 { 配对的 } 为止。"""
    i = src.index(start)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        depth += {"{": 1, "}": -1}.get(src[k], 0)
        if depth == 0:
            return src[i:k + 1]
    raise ValueError(start)


MAIN = r'''
import Foundation
enum RX {
    static func re(_ p: String) -> NSRegularExpression { try! NSRegularExpression(pattern: p) }
    static func groups(_ p: String, _ s: String) -> [String]? {
        let ns = s as NSString
        guard let m = re(p).firstMatch(in: s, range: NSRange(location: 0, length: ns.length)) else { return nil }
        return (0..<m.numberOfRanges).map { m.range(at: $0).location == NSNotFound ? "" : ns.substring(with: m.range(at: $0)) }
    }
    static func first(_ p: String, _ s: String) -> String? {
        guard let g = groups(p, s) else { return nil }
        return g.count > 1 ? g[1] : g[0]
    }
}
enum Markdown { static func inline(_ s: String) -> AttributedString { AttributedString(s) } }
struct ClipMeta { let path: String }
enum DocEdit {
    struct Note { let id: Int; let quote: String; let text: String }
%DOCEDIT%
}
struct ReadingNote {
    struct Item { let id: Int; let section: String; let mark: String; let anchor: String; let notes: [DocEdit.Note] }
    var meta: ClipMeta
    let reflection: String
    let items: [Item]
    let looseNotes: [DocEdit.Note]
    let edited: Date
%READING%
}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]
let out = input.map { t -> [[Any]] in
    ReadingNote.load(ClipMeta(path: "x.md"), text: t, edited: Date()).items.map { [$0.section, $0.mark, $0.notes.map(\.text)] }
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def test_手机读书笔记的范围和电脑一样(tmp_path):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    docs, notes = _read("DocEdits.swift"), _read("ReadingNotes.swift")
    docedit = "\n".join(_chunk(docs, s) for s in ("static func noteDefs(", "static func reflection(", "static func reflectionRange("))
    reading = "\n".join(_chunk(notes, s) for s in ("static func scope(", "static func cleanBold(", "static func load("))
    main = MAIN.replace("%DOCEDIT%", docedit).replace("%READING%", reading)
    (tmp_path / "main.swift").write_text(main, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), os.path.join(IOS, "MarkRule.swift"), str(tmp_path / "main.swift")],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-4000:]
    run = subprocess.run([str(exe)], input=json.dumps([t for _, t, _ in READING_CASES]), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    for (name, text, want), got in zip(READING_CASES, json.loads(run.stdout)):
        py = [[it["section"], it["mark"], it["notes"]] for it in an.reading_note(text)["items"]]
        assert got == py == [list(w) for w in want], name
