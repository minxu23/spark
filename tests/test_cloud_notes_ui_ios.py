"""手机云端文章的笔记界面（apps/mobile-ios/Spark/CloudNoteMarkup.swift、CloudNotesViews.swift、CloudViews.swift）。

- 纯逻辑（CloudNoteMarkup）：swiftc 编出探针，对着 Shared/PublicSkeleton.swift 跑：记号只插不改字、去掉记号能还原、
  一处标记按行切开（不落在行首的 # - > 前面）、选字取 quote 和 before、字数跟 CloudNoteRules 一个数法。
- 静态：界面里要有的入口（笔记按钮、划线、批注…、读后感、公开、N 人划过、昵称重试、设置开关），只读语义（「我的」里的文件不取笔记）、
  笔记文字当纯文本显示、不碰批 8 的接口、本地阅读器的划线菜单没被改动。
界面本身未在模拟器里看过。不联网。
"""

import re
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, decl, needs_swiftc, swift_src  # noqa: E402

MARKUP = swift_src("Spark/CloudNoteMarkup.swift")
SENT = swift_src("Spark/CloudNoteSentinel.swift")
VIEWS = swift_src("Spark/CloudNotesViews.swift")
CLOUD = swift_src("Spark/CloudViews.swift")
MARKDOWN = swift_src("Spark/Markdown.swift")
DOCEDITS = swift_src("Spark/DocEdits.swift")

MAIN = r'''
import Foundation
struct Req: Decodable {
    var md: String
    var marks: [M]
    var units: [String]
    var pieces: [P]
    var quote: String
    var before: String
    var text: String
    struct M: Decodable { var quote: String; var style: String; var people: Int? }
    struct P: Decodable { var unit: Int; var loc: Int; var len: Int }
}
let input = FileHandle.standardInput.readDataToEndOfFile()
let req = try! JSONDecoder().decode(Req.self, from: input)
let sk = PublicSkeleton.build(req.md)
var marks: [CloudNoteMarkup.Mark] = []
for m in req.marks {
    guard case .found(let s, let e) = PublicSkeleton.locate(quote: m.quote, in: sk), let r = sk.sourceRange(s, e) else { continue }
    let st: CloudNoteMarkup.Style = m.style == "people" ? .people(m.people ?? 2) : (m.style == "note" ? .note : .highlight)
    marks.append(.init(range: r, style: st))
}
let marked = CloudNoteMarkup.markup(sk, marks: marks)
let sel = CloudNoteMarkup.selection(units: req.units, pieces: req.pieces.map { (unit: $0.unit, range: NSRange(location: $0.loc, length: $0.len)) })
let out: [String: Any] = [
    "marked": marked,
    "restored": CloudNoteSentinel.strip(marked),
    "source": sk.source,
    "sentinels": marked.unicodeScalars.filter { CloudNoteSentinel.isSentinel($0) }.map { String($0.value, radix: 16) },
    "quote": sel?.quote ?? NSNull(),
    "before": sel?.before ?? NSNull(),
    "exact": CloudNoteMarkup.exactBefore(sk, quote: req.quote, before: req.before),
    "count": CloudNoteMarkup.count(req.text),
]
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def probe():
    return build("cloud_notes_ui", ["Shared/PublicSkeleton.swift", "Spark/CloudNoteSentinel.swift", "Spark/CloudNoteMarkup.swift"], MAIN)


def run(md="", marks=(), units=(), pieces=(), quote="", before="", text=""):
    return probe().run({"md": md, "marks": list(marks), "units": list(units), "pieces": list(pieces),
                        "quote": quote, "before": before, "text": text})


# ---------------------------------------------------------------- 纯逻辑

@needs_swiftc
def test_记号只插不改字_去掉就还原():
    md = "# 标题\n\n第一段有**加粗的字**和[链接文字](http://x.y/z)。\n\n- 列表项里的重点句子\n- 另一项\n\n> 引用里的话\n"
    r = run(md, marks=[{"quote": "加粗的字和链接文字", "style": "highlight"},
                       {"quote": "列表项里的重点句子", "style": "note"},
                       {"quote": "引用里的话", "style": "people", "people": 3}])
    assert r["restored"] == r["source"]
    assert r["marked"] != r["source"]
    # 成对：每种开的个数等于关的个数
    s = r["sentinels"]
    assert s.count("f8f0") == s.count("f8f1") == 1
    assert s.count("f8f2") == s.count("f8f3") == 1
    assert s.count("f8f4") == s.count("f8f6") == 1


@needs_swiftc
def test_跨行的标记按行切开_记号不落在行首的块记号前():
    md = "第一行的字很多很多\n\n- 列表第一项的字\n- 列表第二项的字\n\n结尾的话\n"
    r = run(md, marks=[{"quote": "列表第一项的字列表第二项的字", "style": "highlight"}])
    marked = r["marked"]
    assert "\uf8f0列表第一项的字\uf8f1" in marked
    assert "\uf8f0列表第二项的字\uf8f1" in marked
    assert "- \uf8f0" in marked and "\uf8f0- " not in marked
    assert r["restored"] == r["source"]


@needs_swiftc
def test_没有标记时原样返回():
    r = run("只有一段话。\n", marks=[])
    assert r["marked"] == r["source"] and r["sentinels"] == []


@needs_swiftc
def test_找不到的标记不画_重叠的标记各自成对():
    md = "这是一段用来测试重叠划线的文字内容。\n"
    r = run(md, marks=[{"quote": "用来测试重叠划线", "style": "highlight"},
                       {"quote": "重叠划线的文字", "style": "highlight"},
                       {"quote": "文章里没有这句话", "style": "note"}])
    s = r["sentinels"]
    assert s.count("f8f0") == s.count("f8f1") == 2 and "f8f2" not in s
    assert r["restored"] == r["source"]


@needs_swiftc
def test_选字取quote和before():
    units = ["第一段的最后一句话在这里结束了。", "第二段开头选中这几个字然后继续。"]
    # 选中第二段的「选中这几个字」
    loc = units[1].index("选中这几个字")
    r = run(units=units, pieces=[{"unit": 1, "loc": loc, "len": 6}])
    assert r["quote"] == "选中这几个字"
    # before：前文转骨架，最后 40 个字内
    assert r["before"].endswith("第二段开头") and "最后一句话在这里结束了" in r["before"]
    assert len(r["before"]) <= 40
    # 跨两段：两段的选中部分用换行接起来
    r = run(units=units, pieces=[{"unit": 0, "loc": 6, "len": 4}, {"unit": 1, "loc": 0, "len": 3}])
    assert r["quote"] == units[0][6:10] + "\n" + units[1][0:3]
    # 选的是空白：没有 quote
    r = run(units=["  "], pieces=[{"unit": 0, "loc": 0, "len": 2}])
    assert r["quote"] is None


@needs_swiftc
def test_before取骨架里真正的前文():
    md = "甲乙丙丁说了一句重复的话。\n\n戊己庚辛说了一句重复的话。\n"
    # 重复句：before 对得上第二处
    r = run(md, quote="一句重复的话", before="戊己庚辛说了")
    assert r["exact"].endswith("戊己庚辛说了")
    # 本地找不到：before 原样
    r = run(md, quote="完全没有的句子", before="某某")
    assert r["exact"] == "某某"


@needs_swiftc
def test_字数跟服务端的数法一致():
    r = run(text="  你好 world  ")
    assert r["count"] == len("你好 world")
    r = run(text="e\u0301")      # 组合字符：转 NFC 后是 1 个字
    assert r["count"] == 1
    r = run(text="😀😀")
    assert r["count"] == 2


# ---------------------------------------------------------------- 静态

def test_文章页的入口和只读语义():
    # 只对公共库的条目取笔记；「我的」里的文件不取、不显示
    art = CLOUD[CLOUD.index("struct CloudArticleView"):]
    load = decl(art, "private func load() async")
    assert "!ref.priv" in load and "CloudNotesModel(path: path)" in load and "m.load(md: r.text)" in load
    assert "!r.fromCache" in load        # 离线时不取
    assert "private var noting: Bool { !ref.priv" in CLOUD
    assert 'Label("笔记", systemImage: "note.text")' in CLOUD
    assert "if !ref.priv, let notes, notes.available" in CLOUD
    # 取不到静默：load(md:) 里用 try?，没有弹错
    assert "try? await CloudNotesAPI.view(path: path)" in VIEWS
    # 带公式的整篇交给网页排，不画标记、不接选字
    assert "MathHTML.hasMath(plain)" in CLOUD and "!mathy" in CLOUD
    # 点笔记回到文中位置，找不到不处理
    assert "DocNotes.blockIndex(of: first, in: blocks)" in CLOUD and "guard let i" in CLOUD


def test_笔记区的功能():
    for s in ("写读后感", "修改文字", "改为私有", '"公开"', "原文已变", "别人公开的", "删除这条笔记？", "删除后不能恢复。"):
        assert s in VIEWS, s
    assert "CloudNotesAPI.highlight(path:" in VIEWS and "CloudNotesAPI.note(path:" in VIEWS
    assert "CloudNotesAPI.reflection(path:" in VIEWS and "CloudNotesAPI.update(id:" in VIEWS and "CloudNotesAPI.delete(id:" in VIEWS
    # 划线没有公开开关
    assert "n.kind != CloudNoteKind.highlight.rawValue" in VIEWS and "kind != .highlight else { return }" in VIEWS
    # 别人的笔记不显示账号 id
    other = decl(VIEWS, "private func otherRow(")
    assert "account" not in other.lower() and "n.nickname" in other
    # 原文和文字一律纯文本，不当 Markdown（verbatim）
    assert "Text(verbatim: n.quote)" in VIEWS and "Text(verbatim: n.text)" in VIEWS and "Text(verbatim: q)" in VIEWS
    # 批注 2000、读后感 10000，显示计数
    assert '"\\(used) / \\(draft.limit)"' in VIEWS
    assert "CloudNoteRules.reflectionMax" in VIEWS and "CloudNoteRules.noteMax" in VIEWS
    # 仅图标的按钮有读屏标签
    assert '.accessibilityLabel("更多")' in VIEWS


def test_昵称重试():
    run_fn = decl(VIEWS, "func run(")
    assert "e.text == CloudNoteRules.nicknameText && !retried" in run_fn
    assert "askNickname = true" in run_fn
    assert "CloudNicknameSheet()" in VIEWS
    close = decl(VIEWS, "func nicknameClosed()")
    assert "CloudSession.shared.nickname.name != nil" in close and "retried: true" in close


def test_设置里的开关():
    assert "CloudNotesAPI.countHighlights()" in VIEWS and "CloudNotesAPI.setCountHighlights(v)" in VIEWS
    assert "计入「N 人划过」" in VIEWS
    # 失败回滚并提示
    assert "on = old; problem = cloudMessage(error)" in VIEWS
    # 取不到时不显示
    assert "if let on {" in VIEWS
    assert "CloudSocialRow()" in CLOUD


def test_不做批8的接口和本地缓存():
    for s in (VIEWS, MARKUP, SENT):
        assert "/public-notes/highlights" not in s
        assert "UserDefaults" not in s and "write(to:" not in s and "CloudCache" not in s
        assert "print(" not in s and "NSLog" not in s and "os_log" not in s and "Logger(" not in s


def test_本地阅读器的划线菜单没被改动():
    # 本地走原来的分支：云端分支只在 cloud 为真时进入，默认 false
    assert "var cloud = false" in DOCEDITS
    menu = decl(DOCEDITS, "func textView(_ v: UITextView, editMenuForTextIn")
    assert 'UIAction(title: "划重点"' in menu and 'UIAction(title: "取消划线"' in menu
    assert menu.index("if parent.cloud") < menu.index('title: "划重点"')
    # 本地的底色规则不变：不在云端模式时仍然是 markColor
    assert "else if run.backgroundColor != nil { attrs[.backgroundColor] = Self.markColor }" in DOCEDITS
    # MarkdownView：云端分支排在本地 edit 分支前，且 edit 里有 mark 时走本地
    assert "if let cloud, edit?.mark == nil {" in MARKDOWN
    assert "let ord = edit?.mark != nil ? MarkRun.ordinals(" in MARKDOWN
    assert "if CloudNoteSentinel.has(t) { CloudNoteSentinel.apply(&a) }" in MARKDOWN


def test_记号用的私有区字符不跟InlineSource撞():
    inline = swift_src("Spark/InlineSource.swift")
    used = set(re.findall(r'\\u\{(E[0-9A-F]{3}|F8[0-9A-F]{2})\}', inline))
    mine = set(re.findall(r'\\u\{(F8F[0-6])\}', SENT))
    assert mine and not (used & mine)
