"""信息订阅里已有处理记录的付费文章（手机上读成 Episode）也要认 paid，折叠规则才命中。

Library.swift 整个编不了（依赖界面层），所以摘出 Episode、ManifestJSON、Clips.tags 的真实源码，
只给 Category、SummitDates、DocTime、EpisodeRunner 配最小的替身；折叠匹配用真的 OrganizeRules.swift。
新布局（Spark/信息/<订阅>）；老布局「信息跟进」下规则的 folder 本来就要写「信息跟进/…」，不在这里测。
流程同 OrganizeStore.collect 的 Episode 分支：Episode(row:) → useFront(文件头) → rowEntry(paid: e.paid) → foldOf。
"""

import json

from swift_probe import build, decl, needs_swiftc, swift_src

STUBS = r'''
import Foundation
enum Category: String { case summit, series, track, clip, paper, report, note }
enum SummitDates { static func sessionDay(_ e: [String: Any]) -> String { "" } }
enum DocTime {
    enum Published { case at(Date) }
    static func entryPublished(at: String, date: String) -> Published? { nil }
}
enum EpisodeRunner { static let shortSeconds = 180 }
'''

MAIN = r'''
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String: Any]]
var out: [[String: Any]] = []
for c in input {
    var e = Episode(row: c["row"] as! [String: Any], key: "k", folder: "Spark/信息/garymarcus.substack.com",
                    showName: "garymarcus.substack.com", kind: .track)
    e.useFront(c["front"] as! [String: String])
    let main = e.articlePath!.hasPrefix("Spark/") ? String(e.articlePath!.dropFirst(6)) : e.articlePath!
    let row = OrganizeRules.rowEntry(path: main, title: e.title, source: "", url: e.url, paid: e.paid)
    let rules = OrganizeRules.load((c["rules_text"] as! String).data(using: .utf8))
    out.append(["paid": e.paid, "rowPaid": row.paid, "type": row.type,
                "fold": OrganizeRules.foldOf(row, rules).map { $0.name as Any } ?? NSNull()])
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''

SUB = "garymarcus.substack.com"
ROW = {"entry": {"id": "a1", "title": "T", "url": f"https://{SUB}/p/x"}, "relative_path": "2026-12-01 T.md"}


def _rules(where):
    return json.dumps({"rules": [{"id": "0000000000a1", "kind": "fold", "name": "付费", "where": where, "created_at": 1796400001}]}, ensure_ascii=False)


def _probe():
    lib = swift_src("Spark/Library.swift")
    clips = "enum Clips {\n    " + decl(swift_src("Spark/Clips.swift"), "static func tags(") + "\n}\n"
    src = (STUBS + decl(lib, "enum ManifestJSON") + "\n" + decl(lib, "struct Episode:") + "\n" + clips + "\n"
           + MAIN)
    return build("fold_paid_episode", ["Spark/OrganizeRules.swift"], src)


@needs_swiftc
def test_付费的信息文章_有处理记录也被付费规则折叠():
    where = {"types": ["track"], "folder": f"信息/{SUB}", "paid": True}
    cases = [
        {"row": ROW, "front": {"paid": "true"}, "rules_text": _rules(where)},
        {"row": ROW, "front": {}, "rules_text": _rules(where)},
        {"row": ROW, "front": {"paid": "false"}, "rules_text": _rules(where)},
        {"row": ROW, "front": {"paid": "true"}, "rules_text": _rules({"types": ["track"], "folder": f"信息/{SUB}"})},
    ]
    out = _probe().run(cases)
    assert out[0]["type"] == "track"
    assert out[0]["paid"] is True and out[0]["rowPaid"] is True
    assert out[0]["fold"] == "付费"
    assert out[1]["paid"] is False and out[1]["fold"] is None
    assert out[2]["paid"] is False and out[2]["fold"] is None
    assert out[3]["fold"] == "付费"  # 没有 paid 条件的规则照旧命中


def test_collect_的_Episode_分支把_paid_传给_rowEntry():
    src = swift_src("Spark/OrganizeStore.swift")
    assert 'rowEntry(path: main, title: e.title, source: "", url: e.url, paid: e.paid)' in src


def test_collect_的_full_条目也带_paid_且只有信息文章为真():
    src = swift_src("Spark/OrganizeStore.swift")
    assert 'full.paid = (meta?.paid ?? false) && type == "track"' in src
    assert 'full.paid = e.paid && type == "track"' in src
