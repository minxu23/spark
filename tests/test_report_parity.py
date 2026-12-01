"""F0（决定 9）：手机自己跑的「出报告」，纯函数跟电脑端同名逻辑对照。
手机端：Spark/ReportRunner.swift（ReportRunner）。电脑端：apps/notes2insight/pipeline.py、output_paths.py，core/digest.py。
比的是：关注点句子、去噪和分块、摘要卡拼接（含长度预算）、归纳分批、骨架解析、章节标题层级整理、文件名短标题、
frontmatter 值的引号规则、日期范围、报告文件夹名，还有各段提示词的模板文字。
报告整篇的组装（assemble）两边有意不同（手机版的说明文字、检索词附录写法不一样），不比。"""

import pytest

from apps.notes2insight import output_paths, pipeline
from core import digest
from tests.swift_probe import build, decl, needs_swiftc, swift_src, triple

pytestmark = needs_swiftc

PROMPT_NAMES = [("commonRules", "_COMMON_RULES"), ("digestPrompt", "DIGEST_PROMPT"), ("mergeChunkPrompt", "MERGE_CHUNK_PROMPT"),
                ("frameworkPrompt", "FRAMEWORK_PROMPT"), ("premergePrompt", "PREMERGE_PROMPT"),
                ("composeHeaderPrompt", "COMPOSE_HEADER_PROMPT"), ("composeChapterPrompt", "COMPOSE_CHAPTER_PROMPT"),
                ("composeTailPrompt", "COMPOSE_TAIL_PROMPT")]


def _main() -> str:
    rr = swift_src("Spark/ReportRunner.swift")
    rx = decl(swift_src("Spark/LocalNotes.swift"), "enum RX")
    consts = "\n".join(["static let chunkChars = 28_000", "static let frameworkBatchChars = 90_000", "static let composeContextChars = 70_000"])
    prompts = "\n".join(triple(rr, f"static let {n}") for n, _ in PROMPT_NAMES)
    funcs = "\n".join(decl(rr, f"static func {f}(") for f in (
        "focusClause", "stripNoise", "chunks", "cardBlock", "cardsText", "frameworkBatches", "parseFramework", "cleanSection", "slug",
        "shortTitle", "dateRange", "yamlStr", "topicDirectory"))
    ref = decl(rr, "final class Ref: @unchecked Sendable")
    cluster = "struct Cluster { let no: Int; let topic: String; let summary: String; let tension: String; let noteIDs: [Int] }"
    names = ", ".join(f'"{n}": ReportRunner.{n}' for n, _ in PROMPT_NAMES)
    return f'''
import Foundation
{rx}
enum ReportRunner {{
{consts}
{prompts}
{ref}
{cluster}
{funcs}
}}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
func strs(_ k: String) -> [String] {{ (input[k] as? [String]) ?? [] }}
func refs(_ k: String) -> [[ReportRunner.Ref]] {{
    ((input[k] as? [[[String: Any]]]) ?? []).map {{ $0.map {{ d in
        let r = ReportRunner.Ref(idx: d["idx"] as! Int, path: d["path"] as! String, title: d["title"] as! String, date: d["date"] as! String, chars: 0)
        r.digest = d["digest"] as! String; return r }} }}
}}
out["prompts"] = [{names}]
out["consts"] = [ReportRunner.chunkChars, ReportRunner.frameworkBatchChars, ReportRunner.composeContextChars]
out["focus"] = strs("focus").map {{ ReportRunner.focusClause($0) }}
out["noise"] = strs("noise").map {{ ReportRunner.stripNoise($0) }}
out["chunks"] = (input["chunks"] as? [[String: Any]] ?? []).map {{ ReportRunner.chunks($0["text"] as! String, $0["size"] as! Int) }}
out["framework"] = strs("frameworks").map {{ fw -> [String: Any] in
    let r = ReportRunner.parseFramework(fw)
    return ["title": r.title, "subtitle": r.subtitle, "clusters": r.clusters.map {{ [$0.no, $0.topic, $0.summary, $0.tension, $0.noteIDs] as [Any] }}] }}
out["section"] = strs("sections").map {{ ReportRunner.cleanSection($0) }}
out["slug"] = (input["slugs"] as? [[String: Any]] ?? []).map {{ ReportRunner.slug($0["t"] as! String, limit: $0["limit"] as! Int) }}
out["short"] = strs("titles").map {{ ReportRunner.shortTitle($0) }}
out["yaml"] = strs("yaml").map {{ ReportRunner.yamlStr($0) }}
out["topicDir"] = strs("topics").map {{ ReportRunner.topicDirectory($0) }}
let groups = refs("refs")
out["range"] = groups.map {{ ReportRunner.dateRange($0) }}
out["cards"] = (input["cards"] as? [[String: Any]] ?? []).map {{ c -> [String: Any] in
    let rs = groups[c["group"] as! Int]
    let ids = (c["ids"] as? [Int]).map {{ Set($0) }}
    return ["text": ReportRunner.cardsText(rs, ids: ids, budget: c["budget"] as! Int), "block": rs.first.map {{ ReportRunner.cardBlock($0) }} ?? ""] }}
out["batches"] = groups.map {{ ReportRunner.frameworkBatches($0).map {{ $0.map(\\.idx) }} }}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


FOCUS = ["", "   ", "芯片", "  带空白 \n", "含 **星号** 和 {brace}", "多行\n关注点", "一" * 400]
NOISE = ["", "正文", "a\n\n\n\n\nb", "![图](x.png)\n\n\n正文", "x ![a](b) y ![](c)", "  \n\n 前后空白 \n\n  ", "![不闭合](x\n\n\n\n后文", "\n\n\n\n\n", "中\n\n\n英\n\n\n\n\nmix"]
CHUNKS = [
    {"text": "", "size": 10}, {"text": "短", "size": 10}, {"text": "a" * 10, "size": 10}, {"text": "a" * 11, "size": 10},
    {"text": "段落一\n\n段落二\n\n段落三\n\n段落四" * 5, "size": 20},
    {"text": ("中" * 30 + "\n\n") * 6, "size": 50}, {"text": "x" * 100, "size": 30},
    {"text": "ab\n\ncd\n\nef", "size": 4}, {"text": "\n\n" + "x" * 30, "size": 20}, {"text": "a\n\n" + "x" * 40, "size": 20},
    {"text": "x" * 15 + "\n\n" + "y" * 15, "size": 20}, {"text": "x" * 9 + "\n\n" + "y" * 40, "size": 20},
    {"text": "中英 mixed 混排\n\n" * 20, "size": 33},
]
CHUNKS_XF = [{"text": "行尾\r\n\r\n下一段" * 8, "size": 12}]
SECTIONS_XF = ["# a\r\n## b\r\n"]
SLUGS_XF = [("-leading", 28), ("→ 展望", 28), ("—破折号开头", 60)]
FRAMEWORKS = [
    "## 报告标题\n### 算力的下一站：推理成本\n\n## 副标题\n来自 12 篇笔记\n\n### T1. 推理成本\n概括：成本下降\n核心张力：价格 vs 质量\n相关笔记：[1] [3], [5]\n\n### T2. 供给\n概括: 产能\n相关笔记: [2]\n\n## 全局判断\n- x\n",
    "## 报告标题\n标题\n## 副标题\n副\n**T1. 加粗标题**\n概括：甲\n\n#### T2 无标点\n核心张力：乙\n相关笔记：[4]、[7]\n",
    "没有任何标题\n### T3、全角顿号\n相关笔记：无\n\nT4：冒号\n概括：丙\n",
    "## 报告标题\n\n\n## 副标题\n\n",
    "",
    "## 报告标题\n# # 双井号\n### T1. 带 **星** 的 **主题**\n概括：a\n概括：b\n相关笔记：[1][2][10]\n### T01. 前导零\n核心张力：x\n",
    "### T1. 主题甲\n概括：甲\n## 全局判断\n概括：不该被吃进来\n### T2. 主题乙\n相关笔记：[9]\n",
    "## 报告标题\n   带前后空白   \n## 副标题\n  副标题  \n### T1.主题无空格\n### T２. 全角数字\n",
    "### T1. 一\n概括：第一\n概括：第二\n核心张力：张力\n相关笔记：[1]\n相关笔记：[2]\n",
]
SECTIONS = [
    "", "# 一级标题\n正文\n## 二级\n", "## 已经是二级\n正文\n### 三级\n", "### 三级起\n#### 四级\n正文", "```markdown\n## 被围栏包住\n正文\n```",
    "```\n# x\n```", "```md\n# a\n\n# b\n```", "###### 六级\n#### 四级\n", "没有标题的一段话", "#不是标题\n正文", "# 标题\n```python\n# 代码里的注释\n```\n",
    "  \n## 前后空白\n  ", "####### 七个井号\n# 一", "# 中文标题 mixed 标题\n\n正文\n\n# 另一个", "```markdown\n```",
    "　# 全角空格开头\n# x",
]
SLUGS = [(t, lim) for t in [
    "", "  ", "推理成本", "“引号”『书名』《标题》", 'He said "hi" it\'s', "a/b\\c:d：e，f,g。h.i、j|k｜l&m", "___a___", "a__b___c",
    "技术洞察报告", "→—~·", "很长的标题" * 10, "关于算力的与和及的研究" * 4, "x" * 40, "a b c d e f g h i j k l m n o p q r s t u v w x y z", "中文 English 混排 title " * 3,
    "的" * 40, "一二三四五六七八九十一二三四五六七八九十的一二三", "abc_def_ghi_jkl_mno_pqr_stu_vwx_yz", "end→", "ends with dash-",
] for lim in (28, 60)]
TITLES = [
    "技术洞察报告：推理成本的下一步", "技术洞察报告: 英文冒号 English", "RSI：已经走到哪一步", "短：很长的后半部分说明", "没有冒号的一句话标题，带逗号后面还有很多话",
    "A——B——C", "主标题—破折号", "", "技术洞察报告：", "x：y", "很长很长很长很长很长很长很长很长很长很长很长，第二段", "第一句；第二句。第三句", "一二三四五六七八九十一二三四五六七八九十一",
    "技术洞察报告：技术洞察报告：嵌套", "  前后空白：标题  ", "AI 芯片：英伟达 vs AMD",
]
YAML = ["", "  ", "plain", "含冒号: 值", "# 井号开头", "- 横线开头", "带 \"引号\"", "单'引号", "[括号]", "{花括号}", "a & b", "*星*", "!叹号", "a|b", "a>b", "100%", "@at",
        "`反引号`", "a,b", "多行\n值\n三行", "  前导空格", "尾随空格  ", "true", "False", "NULL", "~", "tilde~", "中文 普通 标题", "反斜杠\\后面", "a\tb", "\n\n多\n\n行\n\n"]
TOPICS = ["推理成本", "  前后空白  ", ".隐藏.", "a/b\\c:d*e?f\"g<h>i|j", "tab\there", "x" * 200, "中" * 60, "中" * 51, "🎙️" * 40, "👨‍👩‍👧‍👦" * 10, "..", " . ", "名字.", "a" + "\x01" + "b",
          "é" * 80, "á" * 80]
TOPICS_XF = ["x" * 146 + "\U0001F399\uFE0F", "x" * 145 + "\U0001F468\u200D\U0001F469\u200D\U0001F467\u200D\U0001F466"]


def _ref(i, title="标题", date="2026-11-01", digest="卡片内容", path=None):
    return {"idx": i, "path": path or f"Spark/S/notes/n{i}.md", "title": title, "date": date, "digest": digest}


REF_GROUPS = [
    [],
    [_ref(1)],
    [_ref(1, date="2026-11-05"), _ref(2, date=""), _ref(3, date="2026-10-01")],
    [_ref(1, date=""), _ref(2, date="")],
    [_ref(1, date="2026-11-05"), _ref(2, date="2026-11-05")],
    [_ref(i, title=f"标题{i}", digest="卡" * (40 + i * 10), date=f"2026-0{i % 9 + 1}-01") for i in range(1, 9)],
    [_ref(1, digest=""), _ref(2, digest="有内容"), _ref(3, digest="  \n  ")],
    [_ref(1, digest="  前后空白\n\n"), _ref(2, title="含｜竖线", path="a/b/中文 路径.md")],
    [_ref(i, digest="x" * 30000) for i in range(1, 8)],
    [_ref(1, digest="a" * 89990), _ref(2, digest="b" * 10), _ref(3, digest="c" * 10), _ref(4, digest="d" * 89000)],
    [_ref(1, digest="é" * 50, title="é" * 20), _ref(2, digest="👨‍👩‍👧‍👦" * 30, title="🎙️")],
]
CARD_CASES = [{"group": 5, "budget": b, "ids": ids} for b in (70000, 400, 200, 100, 1) for ids in (None, [2, 4, 6], [])] + \
             [{"group": g, "budget": 70000, "ids": None} for g in (0, 1, 2, 6, 7, 10)] + [{"group": 8, "budget": 70000, "ids": None}, {"group": 10, "budget": 120, "ids": None}]


@pytest.fixture(scope="module")
def got():
    probe = build("reportflow", [], _main())
    return probe.run({"focus": FOCUS, "noise": NOISE, "chunks": CHUNKS + CHUNKS_XF, "frameworks": FRAMEWORKS, "sections": SECTIONS + SECTIONS_XF,
                      "slugs": [{"t": t, "limit": lim} for t, lim in SLUGS + SLUGS_XF], "titles": TITLES, "yaml": YAML, "topics": TOPICS + TOPICS_XF,
                      "refs": REF_GROUPS, "cards": CARD_CASES})


def _py_ref(d):
    return pipeline.NoteRef(idx=d["idx"], path=d["path"], title=d["title"], date=d["date"], chars=0, digest=d["digest"])


# ---------------------------------------------------------------- 提示词模板、常量

def test_limits_match(got):
    assert got["consts"] == [pipeline.CHUNK_CHARS, pipeline.FRAMEWORK_BATCH_CHARS, pipeline.COMPOSE_CONTEXT_CHARS]


@pytest.mark.parametrize("swift_name,py_name", [p for p in PROMPT_NAMES if p[0] != "commonRules"])
def test_prompt_templates_match(got, swift_name, py_name):
    """各段提示词的模板文字（占位符 {xx} 原样）手机和电脑一样。"""
    want = getattr(pipeline, py_name).replace("{{", "{").replace("}}", "}")
    assert got["prompts"][swift_name] == want


@pytest.mark.xfail(strict=True, reason="已知差异：写作纪律最后一条之前那条「中文正文使用中文全角标点（，。：；""）」。Python 源码里的 "
                                       "\"\" 是两个相邻字符串，被拼成了空，电脑实际发给模型的是「（，。：；）」；Swift 的多行字符串里 \"\" 原样保留。"
                                       "电脑那份其实是源码笔误（想写的是弯引号），手机更接近原意；两边发给模型的字不同，要统一就得改电脑那份")
def test_common_rules_match(got):
    assert got["prompts"]["commonRules"] == pipeline._COMMON_RULES


# ---------------------------------------------------------------- 文本处理

def test_focus_clause_match(got):
    assert got["focus"] == [pipeline._focus_clause(f) for f in FOCUS]


def test_strip_noise_match(got):
    assert got["noise"] == [pipeline._strip_noise(t) for t in NOISE]


def test_chunks_match(got):
    assert got["chunks"][:len(CHUNKS)] == [pipeline._chunks(c["text"], c["size"]) for c in CHUNKS]


@pytest.mark.xfail(strict=True, reason="已知差异：分块按 Swift 的「字符」数，\\r\\n 在 Swift 里是 1 个字符，在 Python 里是 2 个码点。"
                                       "带 Windows 换行的笔记（手机上也能收到）分出来的块边界不同，段落边界（\\n\\n）也认不出来")
def test_chunks_crlf(got):
    c = CHUNKS_XF[0]
    assert got["chunks"][len(CHUNKS)] == pipeline._chunks(c["text"], c["size"])


def test_parse_framework_match(got):
    for fw, g in zip(FRAMEWORKS, got["framework"]):
        title, subtitle, clusters = pipeline.parse_framework(fw)
        assert (g["title"], g["subtitle"]) == (title, subtitle), fw
        assert g["clusters"] == [[c.no, c.topic, c.summary, c.tension, c.note_ids] for c in clusters], fw


@pytest.mark.xfail(strict=True, reason="已知差异：整理章节标题时 Swift 按「\\n」拆行，\\r\\n 在 Swift 里是一个字符，拆不开，"
                                       "带 Windows 换行的模型输出（少见）标题层级整理不到位；电脑按行首匹配，能处理")
def test_clean_section_crlf(got):
    assert got["section"][len(SECTIONS)] == pipeline._clean_section(SECTIONS_XF[0])


def test_clean_section_match(got):
    for raw, g in zip(SECTIONS, got["section"]):
        assert g == pipeline._clean_section(raw), raw


# ---------------------------------------------------------------- 文件名、frontmatter

@pytest.mark.xfail(strict=True, reason="已知差异：文件名短标题收尾时，Python 只去掉末尾的「_→-—–~·」，Swift 的 trimmingCharacters 两头都去，"
                                       "标题以「-」「→」「—」开头时手机多去一个字符，文件名跟电脑不同。电脑那份是参照")
def test_slug_leading_symbols(got):
    for (t, lim), g in zip(SLUGS_XF, got["slug"][len(SLUGS):]):
        assert g == pipeline._slug(t, lim), t


def test_slug_match(got):
    for (t, lim), g in zip(SLUGS, got["slug"]):
        assert g == pipeline._slug(t, lim), (t, lim)


def test_short_title_match(got):
    assert got["short"] == [pipeline._short_title(t) for t in TITLES]


def test_yaml_str_match(got):
    assert got["yaml"] == [pipeline._yaml_str(v) for v in YAML]


def test_topic_directory_match(got):
    for t, g in zip(TOPICS, got["topicDir"]):
        try:
            want = output_paths.topic_directory("/x", t).split("/x/", 1)[1]
        except ValueError:
            want = "综合分析"   # 电脑上主题为空会报错；手机用这个名字兜底（出报告前主题必填，走不到）
        assert g == want, t


@pytest.mark.xfail(strict=True, reason="已知差异：文件夹名超过 150 字节时一个一个去掉末尾。Swift 按「字符」去（一个表情、带组合符的字整个去掉），"
                                       "Python 按码点去，留下的名字不同（表情被切成半截的 ZWJ 序列等）。两边在同一笔记库里建的文件夹名会对不上")
def test_topic_directory_truncation_unit(got):
    for t, g in zip(TOPICS_XF, got["topicDir"][len(TOPICS):]):
        assert g == output_paths.topic_directory("/x", t).split("/x/", 1)[1], t


def test_date_range_match(got):
    assert got["range"] == [pipeline._date_range([_py_ref(d) for d in grp]) for grp in REF_GROUPS]


# ---------------------------------------------------------------- 摘要卡拼接、分批

def test_cards_text_and_block_match(got):
    for c, g in zip(CARD_CASES, got["cards"]):
        refs = [_py_ref(d) for d in REF_GROUPS[c["group"]]]
        ids = None if c["ids"] is None else set(c["ids"])
        assert g["text"] == pipeline._cards_text(refs, ids, c["budget"]), c
        if refs:
            assert g["block"] == pipeline._card_block(refs[0]), c


def test_framework_batches_match(got):
    """分批只看有摘要卡的（出报告时先挑出成功的再分批），所以只比每篇都有卡片的组。"""
    for grp, g in zip(REF_GROUPS, got["batches"]):
        if all(d["digest"] for d in grp):
            assert g == [[r.idx for r in b] for b in pipeline._framework_batches([_py_ref(d) for d in grp])], grp
