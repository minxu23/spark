"""手机补译（ClipTranslate.pieces）：不带汉字的译文（署名、网址、公式）也认作译文，不再叠重复行。
跟电脑 core/clip_compose._pieces 同一套规则；Swift 部分摘出来用 swiftc 单独编，不碰笔记库和 ~/.spark。"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(__file__))
from swift_probe import build, decl, needs_swiftc, swift_src  # noqa: E402

SRC = swift_src("Spark/ClipTranslate.swift")

MAIN = """import Foundation
enum ClipTranslate {
%s
%s
%s
%s
    static func probe(_ md: String) -> [String: Any] {
        let items = pieces(md)
        let sent = items.filter { !$0.plain && $0.translated == nil }.map { $0.source }
        let body = items.map { p -> String in
            guard let t = p.translated else { return p.original }
            return "\\(p.original)\\n\\n> \\(p.marker)\\(t)"
        }.joined(separator: "\\n\\n")
        return ["sent": sent, "body": body, "dups": items.map { $0.dupOf != nil }, "translated": items.map { $0.translated != nil }]
    }
}
let md = String(decoding: FileHandle.standardInput.readDataToEndOfFile(), as: UTF8.self)
print(String(decoding: try! JSONSerialization.data(withJSONObject: ClipTranslate.probe(md)), as: UTF8.self))
""" % (decl(SRC, "private struct Piece"), decl(SRC, "static func sameLetters("), decl(SRC, "static func sameText("), decl(SRC, "private static func pieces("))


def test_swift_has_dup_branch():
    assert "var dupOf: Int?" in SRC
    assert 'static func sameLetters(_ a: String, _ b: String) -> Bool' in SRC
    assert "let owner = out[last].dupOf ?? last" in SRC
    assert "sameLetters(String(b.dropFirst(2)), out[owner].source)" in SRC
    assert "out.append(Piece(original: b, plain: true, dupOf: owner))" in SRC
    # 新分支在「已经译过」之后、「图片、代码…不翻译」之前
    assert SRC.index("已经译过的") < SRC.rindex("dupOf ?? last") < SRC.index("图片、代码、表格、单独成行的公式不翻译")


def test_swift_has_same_text_and_marker_rules():
    assert "static func sameText(_ a: String, _ others: [String]) -> Bool" in SRC
    assert "sameText(String(b.dropFirst(2)), [out[owner].marker + tr, tr])" in SRC
    assert "sameLetters(String(b.dropFirst(2)), out[owner].marker + out[owner].source)" in SRC


def test_swift_same_text_branch_before_han_branch():
    # 跟 Python 一样：重复译文的比较在「带汉字就是译文」之前
    assert SRC.index("sameText(String(b.dropFirst(2))") < SRC.index("已经译过的")


def _run(md):
    """pieces 的结果：sent 是会送去翻译的段，body 是 run() 末尾重建出来的正文。"""
    import json
    import subprocess
    exe = build("clip-translate-dup", [], MAIN).exe
    r = subprocess.run([exe], input=md, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_swiftc
def test_署名译成不带汉字_再补译不再叠一行():
    md = "A long English paragraph about agency and acting without permission.\n\n– Devon Eriksen"
    first = _run(md)
    assert len(first["sent"]) == 2                       # 第一次：两段都要译
    once = ("A long English paragraph about agency and acting without permission.\n\n> 关于能动性的一段。\n\n"
            "– Devon Eriksen\n\n> ——Devon Eriksen")
    again = _run(once)
    assert again["sent"] == [] and again["body"] == once       # 不调模型、不加行
    assert again["body"].count("Devon Eriksen") == 2


@needs_swiftc
def test_以前叠出来的重复署名_原样留着_不再翻译():
    md = ("Some English paragraph that is long enough to need a translation here.\n\n> 一段译文\n\n"
          "– Devon Eriksen\n\n> – Devon Eriksen\n\n> – Devon Eriksen\n\n> ——Devon Eriksen")
    got = _run(md)
    assert got["sent"] == []
    assert got["body"] == md


@needs_swiftc
def test_段落后面真正的英文引用_照样翻译():
    md = "We asked the founder about it.\n\n> Agency is the tendency to act rather than wait."
    got = _run(md)
    assert got["sent"] == ["We asked the founder about it.", "Agency is the tendency to act rather than wait."]


@needs_swiftc
def test_网址_公式_标题标记也认作译文():
    md = ("See https://example.com/a-b now.\n\nhttps://example.com/a-b\n\n> https://example.com/a-b\n\n"
          "## Heading One Here\n\n> ## Heading One Here")
    got = _run(md)
    assert got["sent"] == ["See https://example.com/a-b now."]      # 网址行带字母、有同样字母的译文行：不再送
    assert got["body"].count("> ## Heading One Here") == 1


@needs_swiftc
def test_没有字母的行不算同一段():
    got = _run("Some paragraph here.\n\n> ——")
    assert got["sent"] == ["Some paragraph here."]      # 「> ——」没有字母：不是译文，按原来的规则当无字母段原样留着
    assert got["body"] == "Some paragraph here.\n\n> ——"


def _py(md):
    from core import clip_compose as cc
    ps = cc._pieces(md)
    return {"sent": [p["source"] for p in ps if not p["plain"] and not p.get("translated")],
            "dups": [bool(p.get("dup_of")) for p in ps],
            "translated": [bool(p.get("translated")) for p in ps]}


def _same(md):
    """Swift 和电脑 Python 的 pieces 结果一样：送去翻译的段、重复标记、译文标记。"""
    sw = _run(md)
    py = _py(md)
    assert {k: sw[k] for k in py} == py
    return sw


@needs_swiftc
def test_带汉字的重复译文_原样留着_不再翻译():
    md = ("Reynolds, R. et al. A systematic review of chronic disease management.\n\n"
          "> Reynolds, R. 等. A systematic review of chronic disease management. 载于期刊。\n\n"
          "> Reynolds, R. 等. A systematic review of chronic disease management. 载于期刊。\n\n"
          "> Reynolds, R. 等. A systematic review of chronic disease management. 载于期刊。")
    got = _same(md)
    assert got["sent"] == [] and got["dups"] == [False, True, True]


@needs_swiftc
def test_重复译文只差粗斜体_也算重复():
    md = ("B. Wernerfelt. A resource-based view of the firm. In: Strategic Management Journal, 1984.\n\n"
          "> B. Wernerfelt. A resource-based view of the firm. 载于Strategic Management Journal，1984年。\n\n"
          "> B. Wernerfelt. A resource-based view of the firm. 载于***Strategic Management Journal***，1984年。")
    got = _same(md)
    assert got["sent"] == [] and got["dups"] == [False, True]


@needs_swiftc
def test_编号开头的原文_译文叠出来的重复_不再翻译():
    md = ("33. 34. 35. Almond, S. et al. Safety netting in primary care. Br. J. Gen. Pract. 59 (2009).\n\n"
          "> 33. 34. 35. Almond, S. et al. Safety netting in primary care. Br. J. Gen. Pract. 59 (2009).\n\n"
          "> 33. 34. 35. Almond, S. et al. Safety netting in primary care. Br. J. Gen. Pract. 59 (2009).")
    got = _same(md)
    assert got["sent"] == [] and got["translated"][0] and got["dups"] == [False, True]


@needs_swiftc
def test_中文文章里英文字母相同的两段引语_不算重复():
    md = ("Facebook ads are impulse ads, you see it and buy it.\n\n> Facebook广告本质上是冲动消费型的广告。\n\n"
          "> 对于Facebook来讲，这是很大的钱。")
    got = _same(md)
    assert not any(got["dups"])


@needs_swiftc
def test_原文本身是引用_后面跟一样的译文_是一对不是重复():
    md = ("The data model is the interesting part of vector sets.\n\n> 数据模型是向量集合最有意思的部分。\n\n"
          "> VADD mykey FP32 blob item1\n\n> VADD mykey FP32 blob item1")
    got = _same(md)
    assert not any(got["dups"]) and got["translated"][-1]


@needs_swiftc
def test_带编号标记的列表项_译文重复_两边一样():
    md = "1. Some English list item that is long enough here.\n2. Another English list item right here.\n\n> 1. 一段译文\n\n> 1. 一段译文"
    _same(md)
