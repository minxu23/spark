"""折叠组综述：电脑 core/fold_digest.py 和手机 apps/mobile-ios/Spark/FoldDigest.swift 逐字一致。

- 提示词 PROMPT、常量、ITEM_FORMAT、摘要标题、元信息行的写法：从 Swift 源文件里取出文字，跟 Python 比；
- 行为：swiftc 把 FoldDigest.swift（加它用的 OrganizeRules.swift）和探针编在一起，跑同一批输入，
  tldr_of、build_prompt（提示词和给了模型的那几篇）、parse_reply、normalize、is_stale 的结果跟 Python 一样。
没有 swiftc 时行为这一半跳过。
"""

import json
import os
import re
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import fold_digest as fd  # noqa: E402

SPARK = os.path.join(ROOT, "apps", "mobile-ios", "Spark")
SWIFT = os.path.join(SPARK, "FoldDigest.swift")
SRC = open(SWIFT, encoding="utf-8").read()


def _swift_literal(name: str) -> str:
    """Swift 里 static let <name> = \"\"\" … \"\"\" 的内容（去掉缩进，同 Swift 多行字面量的规矩）。"""
    m = re.search(r'static let ' + name + r' = """\n(.*?)\n( *)"""', SRC, re.S)
    assert m, name
    indent = m.group(2)
    lines = m.group(1).split("\n")
    return "\n".join(ln[len(indent):] if ln.startswith(indent) else ln.lstrip(" ") for ln in lines)


def _swift_const(name: str):
    m = re.search(r"static let " + name + r" = (.+)", SRC)
    assert m, name
    v = m.group(1).strip()
    return json.loads(v) if v.startswith('"') else int(v)


def test_提示词逐字一样():
    assert _swift_literal("prompt") == fd.PROMPT


@pytest.mark.parametrize("swift,py", [
    ("other", "OTHER"), ("maxItems", "MAX_ITEMS"), ("titleChars", "TITLE_CHARS"), ("tldrChars", "TLDR_CHARS"),
    ("inputMaxChars", "INPUT_MAX_CHARS"), ("summaryMax", "SUMMARY_MAX"), ("paragraphChars", "PARAGRAPH_CHARS"),
    ("maxThemes", "MAX_THEMES"), ("themeNameChars", "THEME_NAME_CHARS"), ("blurbChars", "BLURB_CHARS"),
    ("noTldr", "NO_TLDR"), ("noDate", "NO_DATE"), ("version", "VERSION"), ("blurbEndsCJK", "BLURB_ENDS_CJK"),
    ("blurbEndsLatin", "BLURB_ENDS_LATIN"), ("prefixMinItems", "PREFIX_MIN_ITEMS"), ("prefixMinWords", "PREFIX_MIN_WORDS"),
    ("prefixMinCJK", "PREFIX_MIN_CJK")])
def test_常量一样(swift, py):
    assert _swift_const(swift) == getattr(fd, py)


def test_前缀比例一样():
    assert float(re.search(r"static let prefixShare = ([0-9.]+)", SRC).group(1)) == fd.PREFIX_SHARE


def test_每篇的写法_摘要标题_元信息行一样():
    assert 'let block = "[\\(shown.count + 1)]｜\\(m.date.isEmpty ? noDate : m.date)｜\\(title.isEmpty ? m.id : title)\\n摘要：\\(tldr.isEmpty ? noTldr : tldr)"' in SRC
    assert fd.ITEM_FORMAT == "[{n}]｜{date}｜{title}\n摘要：{tldr}"
    assert "(?:" + "|".join(fd.SUMMARY_HEADINGS) + ")" in SRC
    assert fd.META_LINE_RE.pattern in SRC
    assert fd.DIRNAME in SRC and list(fd.WRITERS) == ["mac", "iphone", "ipad"] and '["mac", "iphone", "ipad"]' in SRC


# ---------------------------------------------------------------- 行为

HARNESS = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: CommandLine.arguments[1])!) as! [String: Any]
func mem(_ a: Any) -> [FoldDigest.Member] {
    (a as! [[String: String]]).map { FoldDigest.Member(id: $0["id"]!, title: $0["title"]!, date: $0["date"]!, tldr: $0["tldr"]!) }
}
func themes(_ t: [FoldDigest.Theme]) -> [[String: Any]] { t.map { ["name": $0.name, "paths": $0.paths] } }
var out: [String: Any] = [:]
out["tldr"] = (input["tldr"] as! [String]).map { FoldDigest.tldrOf($0) }
out["prompt"] = (input["prompt"] as! [[String: Any]]).map { c -> [String: Any] in
    let ordered = FoldDigest.ordered(mem(c["members"]!))
    let (p, shown) = FoldDigest.buildPrompt(group: c["group"] as! String, ordered: ordered)
    return ["prompt": p, "shown": shown.map(\.id), "ordered": ordered.map(\.id)]
}
out["reply"] = (input["reply"] as! [[String: Any]]).map { c -> [String: Any] in
    let ordered = FoldDigest.ordered(mem(c["members"]!))
    let (_, shown) = FoldDigest.buildPrompt(group: "g", ordered: ordered)
    do {
        let r = try FoldDigest.parseReply(c["text"] as! String, shown: shown, ordered: ordered)
        return ["ok": ["summary": r.summary, "themes": themes(r.themes), "blurbs": r.blurbs]]
    } catch let e as FoldDigest.Failure { return ["error": e.message] } catch { return ["error": "\(error)"] }
}
out["cut"] = (input["cut"] as! [String]).map { FoldDigest.cutBlurb($0) }
out["prefix"] = (input["prefix"] as! [[String]]).map { FoldDigest.sharedPrefix($0) }
out["normalize"] = (input["normalize"] as! [Any]).map { d -> Any in
    guard let obj = d as? [String: Any], let f = FoldDigest.normalize(obj, ruleID: "") else { return NSNull() }
    return ["rule_id": f.ruleID, "rule_name": f.ruleName, "members": f.members, "summary": f.summary, "themes": themes(f.themes),
            "blurbs": f.blurbs, "written_at": f.writtenAt, "written_by": f.writtenBy, "version": 1] as [String: Any]
}
out["encoded"] = try! JSONSerialization.jsonObject(with: FoldDigest.encode(FoldDigest.File(
    ruleID: "0123456789ab", ruleName: "组", members: ["a.md"], summary: ["一段"], themes: [FoldDigest.Theme(name: "其他", paths: ["a.md"])],
    blurbs: ["a.md": "一句"], writtenAt: 1796380200, writtenBy: "iphone")))
FileManager.default.createFile(atPath: CommandLine.arguments[2], contents: try! JSONSerialization.data(withJSONObject: out))
'''

NFD = "é"


def M(i, date="2026-11-%02d", title=None, tldr=None, path=None):
    return {"id": path or f"信息/a16z/2026110{i}_post {i}.md", "title": title if title is not None else f"Post {i}",
            "date": (date % (i + 1)) if "%" in date else date, "tldr": tldr if tldr is not None else f"第 {i} 篇的摘要"}


MEMBERS = [M(1), M(2), M(3, date=""), M(4, date="2026-11-02"), M(5, title="  多  空白\n标题 ", tldr=""),
           M(6, title="", tldr="一" * 500), M(7, path="信息/Caf" + NFD + "/x.md")]

TLDR_CASES = [
    "---\ntitle: x\ntldr: 文件头里的一句\n---\n\n正文",
    '---\ntldr: "带 \\"引号\\" 的"\n---\n正文',
    "---\ntldr:   \n---\n\n## 摘要\n\n摘要这一节 **加粗**\n\n## 正文\n\n别的",
    "---\nx: 1\n---\n# 标题\n- 来源：某处\n- 作者: 某人\n正文第一段 ![图](a.png) 接着\n\n  ## 小结\n不是这一节",
    "没有文件头\n\n## 小结 \n\n小结里的字\n## 下一节",
    "# 只有标题",
    "",
    "---\ntldr: " + "长" * 600 + "\n---\n",
    "  # 缩进的标题\n内容\r\n第二行\twith  tabs",
]

REPLIES = [
    json.dumps({"summary": ["第一段", "  第二段  "], "themes": [{"name": "主题甲", "items": [1, "2", 3]}, {"name": "其他", "items": [4]}],
                "blurbs": {"1": "Post 1：讲了一件事", "2": "第二篇", "9": "不存在"}}, ensure_ascii=False),
    "```json\n" + json.dumps({"summary": "一段\n\n  \n两段", "themes": [], "blurbs": {}}, ensure_ascii=False) + "\n```",
    json.dumps({"summary": [], "themes": []}),
    "不是 JSON",
    json.dumps({"summary": ["x"], "themes": [{"name": "", "items": [1]}, {"name": "A", "items": [1, 2]}, {"name": "B", "items": [True, 2.0, " 3 "]},
                                             {"name": "C", "items": [5]}, {"name": "D", "items": [6]}, {"name": "E", "items": [7]},
                                             {"name": "F", "items": []}, {"name": "G" * 30, "items": [4]}],
                "blurbs": {"1": "post 1 — 去掉重复的标题", "5": "  ", "7": "七" * 60}}, ensure_ascii=False),
    json.dumps({"summary": ["p"] * 5, "themes": "x", "blurbs": []}),
    '{"summary": ["x"],}',
]

NORMALIZE = [
    {"rule_id": "0123456789ab", "rule_name": " 组  名 ", "members": ["b.md", "a.md", "Caf" + NFD + ".md", "a.md"],
     "summary": ["一", ""], "themes": [{"name": "T", "paths": ["a.md", "z.md"]}], "blurbs": {"a.md": " 说明 ", "z.md": "x", "b.md": ""},
     "written_at": 1796380200, "written_by": "iphone"},
    {"rule_id": "0123456789ab", "members": ["a.md"], "summary": [], "written_at": True, "written_by": "pc"},
    {"rule_id": "BAD", "members": ["a.md"], "summary": ["x"]},
    {"rule_id": "0123456789ab", "members": ["a.md", ""], "summary": ["x"]},
    {"rule_id": "0123456789ab", "members": ["a.md"], "summary": "第一段\n\n第二段", "written_at": 12.7, "written_by": "mac"},
] + [{"rule_id": "0123456789ab", "members": ["a.md"], "summary": ["x"], "written_at": t, "written_by": "ipad"}
     for t in (-1, 0, 2 ** 53, 2 ** 53 + 1, 1e300, -0.5, 1796380200.9, "100", None, 10 ** 30)]


CUT = [
    "短的一句。",
    "一" * 60,
    "一" * 61,
    "前半句讲了一件事。" + "后" * 60,
    "第一句。第二句！第三句？" + "长" * 60,
    "分号也算；" + "长" * 70,
    "It costs 3.5 dollars and e.g. more words here, " + "x" * 40,
    "First sentence. Second one! " + "y" * 60,
    "Ends with dot." + "z" * 60,
    "x" * 59 + ".",
    "x" * 59 + ". tail",
    "x" * 60 + ".",
    "  多  空白\n" + "字" * 70,
    "",
]

PREFIX = [
    ["Investing in Linq", "Investing in Acme", "Investing in Foo Bar", "Big Ideas 2027"],
    ["Investing in Linq", "Investing in Acme", "Big Ideas", "Other"],
    ["Investing in Linq", "Investing in Acme"],
    ["a16z 投资短讯：Linq", "a16z 投资短讯：Acme", "a16z 投资短讯：Foo"],
    ["信息简报每周一读第一期", "信息简报每周一读第二期", "信息简报每周一读第三期"],
    ["每周一读：开篇", "每周一读：第二篇", "每周一读：第三篇"],
    ["Investing", "Investing", "Investing"],
    ["Investing in", "Investing in", "Investing in"],
    [" Investing in A", " Investing in B", " Investing in C"],
    ["The A", "The B", "The C"],
    ["Investing in A", "investing in B", "Investing in C", "Investing in D"],
    ["", "", "", "Investing in A"],
    ["Investing  in A", "Investing  in B", "Investing  in C"],
    ["A - B - C", "A - B - D", "A - B - E"],
]


def _py_reply(text, members):
    ordered = fd._order([dict(m) for m in members])
    _p, shown = fd.build_prompt("g", ordered)
    try:
        return {"ok": fd.parse_reply(text, shown, ordered)}
    except fd.DigestError as e:
        return {"error": str(e)}


@pytest.fixture(scope="module")
def swift_out(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("fold_digest")
    (d / "main.swift").write_text(HARNESS, encoding="utf-8")
    exe = str(d / "probe")
    r = subprocess.run(["swiftc", "-o", exe, SWIFT, os.path.join(SPARK, "OrganizeRules.swift"), str(d / "main.swift")],
                       capture_output=True, text=True, timeout=900)
    assert r.returncode == 0, r.stderr[-4000:]
    inputs = {"tldr": TLDR_CASES,
              "prompt": [{"group": "a16z  投资短讯", "members": MEMBERS}, {"group": "空的", "members": []},
                         {"group": "大", "members": [M(i % 9, tldr="字" * 400, path=f"p/{i:03d}.md") for i in range(90)]}],
              "reply": [{"text": t, "members": MEMBERS} for t in REPLIES],
              "normalize": NORMALIZE, "cut": CUT, "prefix": PREFIX}
    (d / "in.json").write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
    p = subprocess.run([exe, str(d / "in.json"), str(d / "out.json")], capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-4000:]
    return inputs, json.loads((d / "out.json").read_text(encoding="utf-8"))


def test_swift_摘要一样(swift_out):
    inputs, out = swift_out
    assert out["tldr"] == [fd.tldr_of(t) for t in inputs["tldr"]]


def test_swift_提示词和给模型的篇目一样(swift_out):
    inputs, out = swift_out
    for c, got in zip(inputs["prompt"], out["prompt"]):
        ordered = fd._order([dict(m) for m in c["members"]])
        prompt, shown = fd.build_prompt(c["group"], ordered)
        assert got["ordered"] == [m["id"] for m in ordered]
        assert got["shown"] == [m["id"] for m in shown]
        assert got["prompt"] == prompt


def test_swift_解析回复一样(swift_out):
    inputs, out = swift_out
    for c, got in zip(inputs["reply"], out["reply"]):
        assert got == _py_reply(c["text"], c["members"]), c["text"][:60]


def test_swift_读回文件一样(swift_out):
    inputs, out = swift_out
    for d, got in zip(inputs["normalize"], out["normalize"]):
        assert got == fd.normalize(d), d


def test_swift_交上去的综述带版本号_时刻是整数_电脑收得下(swift_out, tmp_path):
    _inputs, out = swift_out
    d = out["encoded"]
    assert d["version"] == 1 and isinstance(d["written_at"], int) and d["written_by"] == "iphone"
    assert fd.normalize(d) is not None and fd._ok_time(d["written_at"])


def test_swift_一句话按句末标点截断一样(swift_out):
    inputs, out = swift_out
    assert out["cut"] == [fd.cut_blurb(t) for t in inputs["cut"]]


def test_swift_标题共同前缀一样(swift_out):
    inputs, out = swift_out
    want = [fd.shared_prefix(t) for t in inputs["prefix"]]
    assert out["prefix"] == want
    assert want[0] == "Investing in " and want[1] == "" and want[2] == ""   # 用例里要有去掉的、不够比例的、篇数不够的
