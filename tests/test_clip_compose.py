"""电脑存剪藏（core/clip_compose.py）跟手机（Clips.swift、ClipTranslate.swift）写法一字不差。"""

import json
import os
import re
import shutil
import subprocess
from datetime import date

import pytest

from core import clip_compose as cc

IOS = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark")


def _swift(file):
    with open(os.path.join(IOS, file), encoding="utf-8") as f:
        return f.read()


def _literal(file, name):
    """Swift 多行字符串：去掉跟结尾 \"\"\" 一样的缩进，最后一个换行不算（Swift 的规则）。"""
    m = re.search(rf'static let {name} = """\n(.*?)\n( *)"""', _swift(file), re.S)
    assert m, name
    ind = m.group(2)
    lines = [ln[len(ind):] if ln.startswith(ind) else ln for ln in m.group(1).split("\n")]
    return "\n".join(lines).replace('\\"', '"')


def test_prompts_same_as_phone():
    assert _literal("Clips.swift", "summaryPrompt") == cc.SUMMARY_PROMPT
    assert _literal("Clips.swift", "guidePrompt") == cc.GUIDE_PROMPT
    assert _literal("Clips.swift", "paperPrompt") == cc.PAPER_PROMPT
    assert f"static let guideMinChars = {cc.GUIDE_MIN_CHARS}" in _swift("Clips.swift")
    assert _literal("Clips.swift", "deepPrompt") == cc.DEEP_PROMPT
    assert "deepTier" not in _swift("Clips.swift") and "{points}" not in cc.DEEP_PROMPT and "{segments}" not in cc.DEEP_PROMPT
    assert f"static let brief = {cc.BRIEF}, standard = {cc.STANDARD}, detailed = {cc.DETAILED}" in _swift("Clips.swift")
    assert _literal("ClipTranslate.swift", "prompt") == cc.TRANSLATE_PROMPT
    src = _swift("Clips.swift")
    assert f'(paper ? paperTitleAsk : "{cc.TITLE_ASK[:-2]}\\n\\n") + prompt' in src
    assert f'static let paperTitleAsk = "{cc.PAPER_TITLE_ASK[:-2]}\\n\\n"' in src
    assert f'prompt = "{cc.IMAGES_ASK[:-2]}\\n\\n" + prompt' in src
    assert "已经用过的标签（合适就沿用同一个写法，不合适再起新的）：" in src and cc.EXISTING_TAGS.startswith("\n已经用过的标签")
    assert f"static let batchChars = {cc.TRANSLATE_BATCH_CHARS}" in _swift("ClipTranslate.swift")


ARTICLE = {"url": "https://example.com/a/b", "title": "A: b/c?", "source": "Example", "published": "2026-11-01",
           "markdown": "Hello **world**.\n\n![](attachments/0123456789abcdef.jpg)\n", "images": {}}


def test_file_name_and_render_match_phone_layout():
    d = date(2026, 11, 9)
    assert cc.file_name("A: b/c?", d) == "20261109_A  b c.md", "跟手机一样：只换掉特殊字符，原有空格不合并"
    assert cc.file_name("", d) == "20261109_未命名.md"
    assert cc.file_name("长" * 70, d) == "20261109_" + "长" * 60 + ".md"
    text = cc.render(ARTICLE, "备注\n两行", {"tldr": "一句话", "tags": ["AI芯片", "OpenAI"], "body": "- 要点"}, d)
    assert text == (
        '---\ntitle: "A: b/c?"\nsource: "Example"\nurl: "https://example.com/a/b"\npublished: 2026-11-01\n'
        'clipped: 2026-11-09\ntags: ["AI芯片", "OpenAI"]\ntldr: "一句话"\nnote: "备注\\n两行"\n---\n\n'
        "# A: b/c?\n\n- 来源：Example\n- 发布时间：2026年11月01日\n- 收录时间：2026年11月09日\n- 备注：备注 两行\n\n"
        "## 摘要\n\n一句话\n\n- 要点\n\n"
        "## 正文\n\nHello **world**.\n\n![](attachments/0123456789abcdef.jpg)\n\n[阅读原文](https://example.com/a/b)\n")


def test_summary_prompt_and_parse():
    seen = {}

    def ask(prompt, **kw):
        seen.update(kw, prompt=prompt)
        return "**TITLE**：《起的标题》\nTLDR: 核心结论\nTAGS: AI芯片，#OpenAI, 太长太长太长太长太长太长的标签\n- 第一\n* 第二\n其他话"

    s = cc.summarize(dict(ARTICLE, titleGuessed=True), ["具身智能"], ask)
    assert s == {"tldr": "核心结论", "tags": ["AI芯片", "OpenAI"], "body": "- 第一\n- 第二", "title": "起的标题"}
    assert seen["prompt"].startswith(cc.TITLE_ASK + "你是资讯编辑")
    assert "已经用过的标签（合适就沿用同一个写法，不合适再起新的）：具身智能\n" in seen["prompt"]
    assert "![](" not in seen["prompt"] and seen["max_tokens"] == 1500 and seen["timeout"] == 180
    assert cc.parse_summary("- 只有要点")["tldr"] == "只有要点"
    with pytest.raises(cc.SummaryError):
        cc.parse_summary("随便说说")


GUIDE_RAW = """TLDR: 一句话结论
TAGS: 家庭堆肥，阳台园艺
## 这篇在讲什么
第一段。

第二段。
# 核心观点或方法
- 要点甲
* 要点乙
---
### 局限与争议
正文没有提到。
"""


def _article(n):
    return dict(ARTICLE, markdown="字" * n)


def test_guide_threshold_picks_prompt():
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return GUIDE_RAW if prompt.startswith("你是资讯编辑。下面是我收藏的一篇长文章") else "TLDR: 短\n- 要点"

    cc.summarize(_article(cc.GUIDE_MIN_CHARS), [], ask)       # 刚好到门槛：还是短文
    cc.summarize(_article(cc.GUIDE_MIN_CHARS + 1), [], ask)   # 超过一个字：导读
    assert seen[0][0].startswith("你是资讯编辑。下面是我收藏的一篇文章") and seen[0][1]["max_tokens"] == 1500
    assert seen[1][0].startswith("你是资讯编辑。下面是我收藏的一篇长文章") and seen[1][1]["max_tokens"] == 3000
    # 图片不算字数
    img = dict(ARTICLE, markdown="![](a.jpg)\n\n" * 2000 + "短")
    assert cc.summary_level(cc.level_chars(cc._summary_text(img))) == cc.BRIEF
    # 标题、图片提示照样加在导读前面
    p = cc.summary_prompt(dict(_article(6000), titleGuessed=True), ["具身智能"], with_images=True)
    assert p.startswith(cc.IMAGES_ASK + cc.TITLE_ASK + "你是资讯编辑") and "已经用过的标签" in p


def test_parse_guide():
    s = cc.parse_summary(GUIDE_RAW, guide=True)
    assert s["tldr"] == "一句话结论" and s["tags"] == ["家庭堆肥", "阳台园艺"]
    assert s["body"] == ("### 这篇在讲什么\n第一段。\n\n第二段。\n### 核心观点或方法\n- 要点甲\n* 要点乙\n### 局限与争议\n正文没有提到。")
    assert "\n## " not in "\n" + s["body"] and not s["body"].startswith("## ")
    # 缺 TLDR：用第一句顶上；缺 TAGS：没有标签；都没有：报错
    s = cc.parse_summary("### 小标题\n- 第一句话很长" + "长" * 60 + "\n后面", guide=True)
    assert s["tldr"] == ("第一句话很长" + "长" * 60)[:40] and s["tags"] == []
    s = cc.parse_summary("TLDR: 只有结论\n正文一段", guide=True)
    assert s == {"tldr": "只有结论", "tags": [], "body": "正文一段", "title": ""}
    with pytest.raises(cc.SummaryError):
        cc.parse_summary("TAGS: 甲\n### 空的", guide=True)


def test_short_path_unchanged():
    raw = "TLDR: 核心结论\nTAGS: AI芯片\n\n## 不是要点\n- 第一\n* 第二\n\n其他话\n### 小标题"
    s = cc.parse_summary(raw)
    assert s == {"tldr": "核心结论", "tags": ["AI芯片"], "body": "- 第一\n- 第二", "title": ""}
    prompt = cc.summary_prompt(_article(cc.GUIDE_MIN_CHARS), [])
    assert prompt == cc.SUMMARY_PROMPT.replace("{source}", "Example").replace("{title}", "A: b/c?") \
        .replace("{existing}", "").replace("{text}", "字" * cc.GUIDE_MIN_CHARS)


def test_guide_file_has_no_extra_h2_section():
    d = date(2026, 11, 9)
    s = cc.parse_summary(GUIDE_RAW, guide=True)
    text = cc.render(ARTICLE, "", s, d)
    assert re.findall(r"(?m)^## .*", text) == ["## 摘要", "## 正文"]
    assert "tldr: \"一句话结论\"" in text
    # 重写摘要（with_summary）后也只有这两节，正文不动
    again = cc.with_summary(text, dict(s, body="### 新\n内容"))
    assert re.findall(r"(?m)^## .*", again) == ["## 摘要", "## 正文"]
    assert cc.body_of(again) == cc.body_of(text)


def test_translate_pairs_and_retries():
    md = "# Title here\n\nFirst paragraph.\n\n- item one\n- item two\n\n```\ncode\n```\n\n> A quoted line."
    calls = []

    def ask(prompt, **kw):
        calls.append(prompt)
        nums = re.findall(r"^\[(\d+)\]", prompt.split("===== 原文 =====")[1], re.M)
        if len(calls) == 1:   # 第一次漏了最后一段，第二次补上
            nums = nums[:-1]
        return "\n".join(f"[{n}] 译文{n}" for n in nums)

    out, missed = cc.translate(md, ask)
    assert missed == 0 and len(calls) == 2
    assert out == ("# Title here\n\n> # 译文0\n\nFirst paragraph.\n\n> 译文1\n\n- item one\n\n> - 译文2\n\n"
                   "- item two\n\n> - 译文3\n\n```\ncode\n```\n\n> A quoted line.\n\n> 译文5"), "原文的引用保留「> 」"
    assert cc.needs_translation("English " * 40) and not cc.needs_translation("中文" * 200)


def test_display_math_is_not_translated_or_counted_as_missing():
    md = "An English paragraph about memory stores and attention.\n\n$$W = \\sum_{i=1}^{M} v_i k_i$$\n\nAnother English paragraph here."
    out, missed = cc.translate(md, lambda p, **kw: "\n".join(f"[{n}] 译文{n}" for n in re.findall(r"^\[(\d+)\]", p, re.M)))
    assert "$$W = \\sum_{i=1}^{M} v_i k_i$$\n\nAnother" in out and "> $$" not in out and missed == 0
    # 公式块、表格行（译出来跟原文一样）都不算没译
    body = out + "\n\nReLU MLP\u3000$V\\transpose \\operatorname{ReLU}(Kx)$\u3000$2d_k$\u3000128 more\n\n> ReLU MLP\u3000$V$\u3000128 more"
    assert cc.untranslated(body) == 0
    assert cc.untranslated("A long English paragraph that has no translation after it at all.") == 1


def test_translate_keeps_existing_translations_and_sends_only_missing():
    half = ("First English paragraph.\n\n> 第一段（旧译文，不能动）\n\n"
            "- item one\n\n> - 条目一\n\n"
            "Second English paragraph without translation.\n\n"
            "> A quoted English line.\n\n> 引用的旧译文\n\n"
            "- item two")
    sent = []

    def ask(prompt, **kw):
        body = prompt.split("===== 原文 =====")[1]
        sent.append(body)
        return "\n".join(f"[{n}] 新译{n}" for n in re.findall(r"^\[(\d+)\]", body, re.M))

    out, missed = cc.translate(half, ask)
    assert missed == 0 and len(sent) == 1
    assert "Second English paragraph" in sent[0] and "item two" in sent[0]
    assert "First English" not in sent[0] and "item one" not in sent[0] and "A quoted" not in sent[0]
    assert out == ("First English paragraph.\n\n> 第一段（旧译文，不能动）\n\n- item one\n\n> - 条目一\n\n"
                   "Second English paragraph without translation.\n\n> 新译2\n\n"
                   "> A quoted English line.\n\n> 引用的旧译文\n\n- item two\n\n> - 新译4")


def test_guide_heading_named_body_becomes_bold():
    """导读里的小标题叫「正文」「摘要」时改成加粗行，不留下能被「## 正文」匹配到的行。"""
    out = cc.parse_summary("TLDR: 一句话\n### 正文\n一段\n## 摘要\n又一段\n### 核心观点或方法\n第三段", guide=True)
    assert "## 正文" not in out["body"] and "## 摘要" not in out["body"]
    assert "**正文**" in out["body"] and "**摘要**" in out["body"] and "### 核心观点或方法" in out["body"]


# ---------------------------------------------------------------- 译文合理性：漏编号并段的译文不收

MERGE_MD = ("## 3. The FDE role at OpenAI\n\n"
            "Colin Jarvis is the head of the forward deployed engineering team at OpenAI.\n\n"
            "He joined in 2023 after working on consulting projects for large enterprise customers.")
GOOD = ["OpenAI的FDE角色", "Colin Jarvis是OpenAI前线部署工程团队的负责人。", "他2023年加入，此前为大型企业客户做咨询项目。"]


def _nums(prompt):
    return [int(n) for n in re.findall(r"^\[(\d+)\]", prompt.split("===== 原文 =====")[1], re.M)]


def test_translation_dropping_a_number_is_not_merged_into_previous():
    calls = []

    def ask(prompt, **kw):
        calls.append(_nums(prompt))
        if len(calls) == 1:   # 第 1 段漏写「[1]」：它的译文被接到第 0 段后面
            return f"[0] {GOOD[0]}\n{GOOD[1]}\n[2] {GOOD[2]}"
        return "\n".join(f"[{n}] {GOOD[n]}" for n in _nums(prompt))

    out, missed = cc.translate(MERGE_MD, ask)
    assert calls == [[0, 1, 2], [0, 1, 2]], "并段的第 0 段被拒收，第 0、1 段都进入重试（重试沿用整批提示词）"
    assert missed == 0
    assert out == ("## 3. The FDE role at OpenAI\n\n> ## OpenAI的FDE角色\n\n"
                   "Colin Jarvis is the head of the forward deployed engineering team at OpenAI.\n\n> " + GOOD[1] + "\n\n"
                   "He joined in 2023 after working on consulting projects for large enterprise customers.\n\n> " + GOOD[2])


def test_merged_translation_that_repeats_stays_untranslated():
    out, missed = cc.translate(MERGE_MD, lambda p, **kw: f"[0] {GOOD[0]}\n{GOOD[1]}\n[2] {GOOD[2]}")
    assert missed == 2 and "> ## " not in out and GOOD[1] not in out, "重试还是并段：两段都保持原文，计入没译成"
    assert out.count("> " + GOOD[2]) == 1


def test_merged_heading_with_period_is_rejected_even_if_short():
    assert not cc.translation_plausible("Title", "标题。第二句", True)
    assert cc.translation_plausible("Title", "标题", True)


def test_long_but_normal_translation_is_accepted():
    src = "x" * 100
    assert cc.translation_plausible(src, "译" * 140, False) and not cc.translation_plausible(src, "译" * 141, False)
    assert cc.translation_plausible("x" * 10, "译" * 36, False) and not cc.translation_plausible("x" * 10, "译" * 37, False)
    assert cc.translation_plausible("x" * 10, "译" * 40, True) and not cc.translation_plausible("x" * 10, "译" * 41, True)
    out, missed = cc.translate("A short English line about caches.\n\nAnother English paragraph about queues.",
                               lambda p, **kw: "[0] " + "译" * 60 + "\n[1] 好")
    assert missed == 0 and "> " + "译" * 60 in out, "原文 34 字，译文 60 字：在 1.15 倍加 25 以内"


def test_translation_folded_into_two_lines_is_still_accepted():
    out, missed = cc.translate("A fairly long English sentence that the model may fold in two.",
                               lambda p, **kw: "[0] 模型有时把一段译文\n折成了两行")
    assert missed == 0 and out.endswith("> 模型有时把一段译文 折成了两行")


# 共用用例表：(原文, 译文, 是标题)；手机端 TranslationRule.plausible 用 swiftc 单独编出来跑同一张表
PLAUSIBLE_CASES = [
    ("Title", "标题", True), ("Title", "标题。第二句", True), ("", "x" * 20, True), ("", "x" * 21, True),
    ("x" * 10, "译" * 40, True), ("x" * 10, "译" * 41, True), ("x" * 10, "a.b。", True),
    ("x" * 100, "译" * 140, False), ("x" * 100, "译" * 141, False), ("x" * 10, "译" * 36, False), ("x" * 10, "译" * 37, False),
    ("", "译" * 25, False), ("", "译" * 26, False), ("x" * 20, "。" * 48, False), ("x" * 20, "。" * 49, False),
    ("a😀b", "译" * 28, False), ("a😀b", "译" * 29, False), ("éé", "译" * 28, False), ("éé", "译" * 29, False),
    ("🇯🇵🇯🇵", "译" * 30, True), ("🇯🇵🇯🇵", "译" * 29 + "。", True),
    ("The FDE role at OpenAI", "OpenAI的FDE角色 Colin Jarvis是OpenAI前线部署工程团队的负责人。", True),
]

TRANSLATION_RULE = os.path.join(IOS, "TranslationRule.swift")


def test_translation_rule_constants_same_as_phone():
    src = _swift("TranslationRule.swift")
    assert f"static let headingFactor = {cc.HEADING_FACTOR}, headingSlack = {cc.HEADING_SLACK}" in src
    assert f"static let bodyPercent = {cc.BODY_PERCENT}, bodySlack = {cc.BODY_SLACK}" in src
    assert 'return !translated.contains("。") && t <= s * headingFactor + headingSlack' in src
    assert "return t * 100 <= s * bodyPercent + bodySlack * 100" in src
    assert "TranslationRule.plausible(source: items[i].source, translated: t, heading: items[i].marker.hasPrefix(\"#\"))" in _swift("ClipTranslate.swift")


def test_translation_rule_same_on_phone(tmp_path):
    import json
    import shutil
    import subprocess
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    main = tmp_path / "main.swift"
    main.write_text('import Foundation\n'
                    'let rows = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[Any]]\n'
                    'print(rows.map { TranslationRule.plausible(source: $0[0] as! String, translated: $0[1] as! String, heading: $0[2] as! Bool) ? "1" : "0" }.joined())\n',
                    encoding="utf-8")
    exe = tmp_path / "rule"
    r = subprocess.run(["swiftc", "-o", str(exe), TRANSLATION_RULE, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], input=json.dumps(PLAUSIBLE_CASES), capture_output=True, text=True, timeout=60)
    want = "".join("1" if cc.translation_plausible(*c) else "0" for c in PLAUSIBLE_CASES)
    assert run.stdout.strip() == want
    assert "0" in want and "1" in want


# 整理稿逐段翻译的两条规则，电脑和手机用同一张表：舞台提示段不送去翻译；回复的编号不是 1..n 整批不收
CUE_CASES = [
    "[applause]", "[Applause]", " [laughter] ", "[Music] [applause]", "**Host**：[Laughter]", "**Host**: [applause]",
    "[applause] Thanks", "Thanks [applause]", "[see note](http://x.com/a)", "![img](a.png)", "[1]", "[]", "[" + "a" * 40 + "]",
    "[" + "a" * 41 + "]", "[a(b)]", "[a\nb]", "[applause]\n[laughter]", "**Host**：", "**Host**：[applause] ok", "", "(applause)", "[掌声]",
]
COMPLETE_CASES = [([1, 2, 3], 3), ([3, 1, 2], 3), ([1, 2], 3), ([1, 2, 3, 4], 3), ([2, 3], 3), ([1, 3], 3), ([], 1), ([1], 1), ([0, 1], 1)]


def test_speech_translation_rules_same_on_phone(tmp_path):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    main = tmp_path / "main.swift"
    main.write_text('import Foundation\n'
                    'let d = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: [Any]]\n'
                    'print((d["cue"] as! [String]).map { TranslationRule.isStageCue($0) ? "1" : "0" }.joined())\n'
                    'print((d["complete"] as! [[Any]]).map { TranslationRule.numbersComplete($0[0] as! [Int], count: $0[1] as! Int) ? "1" : "0" }.joined())\n',
                    encoding="utf-8")
    exe = tmp_path / "cue"
    r = subprocess.run(["swiftc", "-o", str(exe), TRANSLATION_RULE, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], input=json.dumps({"cue": CUE_CASES, "complete": COMPLETE_CASES}), capture_output=True, text=True, timeout=60)
    want_cue = "".join("1" if cc.is_stage_cue(c) else "0" for c in CUE_CASES)
    want_complete = "".join("1" if cc.numbers_complete(g, n) else "0" for g, n in COMPLETE_CASES)
    assert run.stdout.split() == [want_cue, want_complete]
    assert "0" in want_cue and "1" in want_cue and "0" in want_complete and "1" in want_complete


def test_speech_translation_rules_python_values():
    assert [c for c in CUE_CASES if cc.is_stage_cue(c)] == [
        "[applause]", "[Applause]", " [laughter] ", "[Music] [applause]", "**Host**：[Laughter]", "**Host**: [applause]",
        "[1]", "[" + "a" * 40 + "]", "[a\nb]", "[掌声]"]
    assert [cc.numbers_complete(g, n) for g, n in COMPLETE_CASES] == [True, True, False, False, False, False, False, True, False]


def test_speech_script_uses_rules_on_phone():
    src = _swift("SpeechScript.swift")
    assert "TranslationRule.numbersComplete(Array(got.keys), count: batch.count)" in src
    assert "TranslationRule.isStageCue($0.1)" in src
    assert "TranslationRule.plausible(source: batch[j - 1].1, translated: t, heading: batch[j - 1].1.hasPrefix(\"#\"))" in src


GUIDE_LINES = [
    "### 正文", "## 正文", "# 正文", "#### 摘要", "##正文", "# 摘要", "###  摘要", "###\u3000正文", "###\u00a0摘要",
    "### 正文：", "### 正文与摘要", "### 摘要的摘要", "正文", "摘要", "**正文**", "### **正文**", "#正文摘要",
    "### 核心观点或方法", "### 在讲什么", "# 大标题", "## 二级标题", "#三级标题没有空格", "#### 四级标题", "普通一段话。",
    "- 一条要点", "* 另一条", "---", "-----", "***", "_____", "- - -", "--", "==", "", "## ", "# ", "###",
]


def test_guide_lines_same_as_phone(tmp_path):
    """手机 GuideLine.keep（Foundation 单独编出来）和电脑 parse_summary(guide=True) 对同一张行表留下的行一样，
    小标题「正文」「摘要」改成加粗行这一条也在里面。"""
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    main = tmp_path / "main.swift"
    main.write_text(
        "import Foundation\n"
        "let lines = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]\n"
        "let out: [Any] = lines.map { GuideLine.keep($0) ?? NSNull() }\n"
        "print(String(decoding: try! JSONSerialization.data(withJSONObject: out), as: UTF8.self))\n", encoding="utf-8")
    src = os.path.join(IOS, "GuideLine.swift")
    exe = tmp_path / "guide"
    r = subprocess.run(["swiftc", "-o", str(exe), src, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    sent = [ln.strip() for ln in GUIDE_LINES]     # 电脑端先去掉首尾空白再判断
    run = subprocess.run([str(exe)], input=json.dumps(sent), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    got = [x if x is not None else "" for x in json.loads(run.stdout)]
    want = [cc.parse_summary("TLDR: t\n" + ln, guide=True)["body"] for ln in GUIDE_LINES]
    assert got == want
    assert got[0] == got[1] == got[2] == "**正文**" and got[3] == "**摘要**"
    assert got[GUIDE_LINES.index("---")] == "" and got[GUIDE_LINES.index("### 正文：")] == "### 正文："


# ---------------------------------------------------------------- 论文专用摘要（PAPER_PROMPT）

PAPER_RAW = ("TLDR: 提出新的稀疏注意力\nTAGS: 稀疏注意力，长上下文\n"
             "这篇论文要解决长序列注意力太贵的问题，用分块稀疏的办法，在三个基准上持平全注意力，只在超过 64k 时有退化。\n\n"
             "# 1 Introduction\n介绍背景。\n## 2 方法\n分块选取。\n---\n### 摘要\n### 实验\n结果持平。")


def test_paper_always_uses_paper_prompt_and_clip_unchanged():
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return PAPER_RAW

    short = dict(ARTICLE, markdown="很短的一段。")
    cc.summarize(short, [], ask, paper=True)                           # 很短也走论文提示词
    cc.summarize(_article(cc.GUIDE_MIN_CHARS + 1), [], ask, paper=True)
    assert len(seen) == 2
    assert all(p.startswith("你是资讯编辑。下面是我收藏的一篇论文") and kw["max_tokens"] == 4000 for p, kw in seen)
    # 不传 paper（剪藏）：一个字都没变
    assert cc.summary_prompt(short, []) == cc.SUMMARY_PROMPT.replace("{source}", "Example").replace("{title}", "A: b/c?") \
        .replace("{existing}", "").replace("{text}", "很短的一段。")
    assert cc.summary_prompt(_article(cc.GUIDE_MIN_CHARS + 1), []).startswith("你是资讯编辑。下面是我收藏的一篇长文章")
    p = cc.summary_prompt(dict(short, titleGuessed=True), ["具身智能"], with_images=True, paper=True)
    assert p.startswith(cc.IMAGES_ASK + cc.PAPER_TITLE_ASK + "你是资讯编辑。下面是我收藏的一篇论文") and "已经用过的标签" in p


def test_paper_summary_has_no_h2_and_drops_references():
    s = cc.parse_summary(PAPER_RAW, guide=True)
    assert s["tldr"] == "提出新的稀疏注意力" and s["tags"] == ["稀疏注意力", "长上下文"]
    assert s["body"].startswith("这篇论文要解决") and "### 1 Introduction\n介绍背景。\n### 2 方法\n分块选取。" in s["body"]
    assert "\n## " not in "\n" + s["body"] and "**摘要**" in s["body"]
    md = "引言。" * 400 + "\n\n## References\n\n[1] A. Smith. 2020.\n\n## Appendix\n\n附录。"
    p = cc.summary_prompt(dict(ARTICLE, markdown=md), [], paper=True)
    assert "引言。" in p and "[1] A. Smith" not in p and "附录" not in p
    assert "[1] A. Smith" in cc.summary_prompt(dict(ARTICLE, markdown=md), [])   # 剪藏不截


REFERENCE_TEXTS = [
    "正文" * 100 + "\n\n## References\n\n[1] x", "正文" * 100 + "\n\n## 7. REFERENCES\n\n[1] x", "正文" * 100 + "\n\n## VII Bibliography",
    "正文" * 100 + "\n\n## 参考文献\n\n[1] x", "## References\n\n[1] x",                 # 前面没有字：不截
    "目录\n\n## References\n\n" + "正文" * 100 + "\n\n## References\n\n[1] x",            # 前面不到 1/5：找下一个
    "正文\n\n### References\n\n[1] x", "正文\n\n## References and notes\n\n[1] x", "正文\n\nReferences\n\n[1] x",
    "正文" * 100 + "\n\n## 1234 References", "没有参考文献", "", "正文" * 10 + "\n\n## references\n\n" + "x" * 50,
    "正文" * 100 + "\n\n##  References",   # 两个空格：不认
]


def test_before_references_rule():
    got = [cc.before_references(t) for t in REFERENCE_TEXTS]
    assert got[0] == got[1] == got[2] == got[3] == "正文" * 100
    assert got[4] == REFERENCE_TEXTS[4] and got[5] == "目录\n\n## References\n\n" + "正文" * 100
    assert got[6:11] == REFERENCE_TEXTS[6:11] and got[11] == "" and got[12] == "正文" * 10 and got[13] == REFERENCE_TEXTS[13]


def test_references_rule_same_on_phone(tmp_path):
    """手机 Paper.beforeReferences 对同一组文字截出来的一样。"""
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    main = tmp_path / "main.swift"
    main.write_text(
        "import Foundation\n"
        "let texts = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]\n"
        "print(String(decoding: try! JSONSerialization.data(withJSONObject: texts.map { Paper.beforeReferences($0) }), as: UTF8.self))\n",
        encoding="utf-8")
    shared = os.path.join(IOS, "..", "Shared")
    exe = tmp_path / "refs"
    r = subprocess.run(["swiftc", "-o", str(exe), os.path.join(shared, "Paper.swift"), os.path.join(shared, "SparkError.swift"), str(main)],
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], input=json.dumps(REFERENCE_TEXTS), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [cc.before_references(t) for t in REFERENCE_TEXTS]
    src = _swift("Clips.swift")
    assert "paper ? 4000 : deep ? 8000 : guide ? 3000 : 1500" in src and "if paper { text = Paper.beforeReferences(text) }" in src


def test_论文送模型的正文上限放宽_剪藏不变():
    import pathlib
    body = "甲" * 30000 + "乙" * 50000
    art = {"title": "T", "source": "S", "markdown": body}
    assert "乙" * 50000 in cc.summary_prompt(art, [], paper=True)
    assert "乙" not in cc.summary_prompt(art, [])                      # 剪藏照旧截到 30000
    long = {"title": "T", "source": "S", "markdown": "丙" * (cc.PAPER_MAX_CHARS + 10)}
    assert cc.summary_prompt(long, [], paper=True).count("丙") == cc.PAPER_MAX_CHARS
    root = pathlib.Path(__file__).resolve().parent.parent / "apps/mobile-ios"
    assert f"static let maxChars = {cc.PAPER_MAX_CHARS} " in (root / "Shared/Paper.swift").read_text()
    assert "let limit = paper ? Paper.maxChars : 30000" in (root / "Spark/Clips.swift").read_text()
    assert "static let maxPaperChars = Paper.maxChars" in (root / "Spark/PaperRead.swift").read_text()


# ---- 重写摘要时旧摘要里的划线不丢（with_summary；手机 DocEdit.withSummary 跑同一张表）

_HEAD = '---\ntitle: "x"\ntags: ["旧"]\ntldr: "旧的一句"\n---\n\n# x\n\n'
_TAIL = "## 正文\n\n正文里==正文划的==[^note-2]。\n\n[阅读原文](https://e.com/a)\n"
# (名字, 原文件, 新摘要)
SUMMARY_CASES = [
    ("摘要里没划线", _HEAD + "## 摘要\n\n旧的一句\n\n- 要点\n\n" + _TAIL + "\n[^note-2]: 正文批注\n",
     {"tldr": "新的一句", "tags": ["新"], "body": "- 新要点"}),
    ("带批注的划线新摘要里没有：进以前的划线，在读后感和脚注前面",
     _HEAD + "## 摘要\n\n旧的一句，==旧摘要划的==[^note-1]\n\n- ==另一处==\n\n" + _TAIL
     + "\n## 读后感\n\n想法\n\n[^note-1]: 摘要批注\n[^note-2]: 正文批注\n",
     {"tldr": "新的一句", "tags": ["新"], "body": "- 新要点"}),
    ("新摘要里还有同样的字：原处划上，批注跟着",
     _HEAD + "## 摘要\n\n旧的一句，==算力涨价==[^note-1]\n\n" + _TAIL + "\n[^note-1]: 摘要批注\n[^note-2]: 正文批注\n",
     {"tldr": "算力涨价了", "tags": ["新"], "body": "- 算力涨价的原因"}),
    ("没有读后感和脚注：放在最后", _HEAD + "## 摘要\n\n==旧==\n\n" + _TAIL,
     {"tldr": "新", "tags": [], "body": ""}),
    ("以前没有摘要", _HEAD + _TAIL, {"tldr": "新", "tags": ["新"], "body": ""}),
    ("已经有以前的划线一节", _HEAD + "## 摘要\n\n==旧==\n\n" + _TAIL
     + "\n## 以前的划线\n\n重新生成后原文里找不到这几处了，批注还在。\n\n- ==更早的==\n",
     {"tldr": "新", "tags": [], "body": ""}),
    # 下面几条：挨着的两处、同样的字划了两次、字在链接地址里、已经划着的不重复补批注号、前一处在已有划线里的跳过
    ("挨着的两处划线：后一处挨着前一处的等号，放进以前的划线", _HEAD + "## 摘要\n\n==机器==和==学习==\n\n" + _TAIL,
     {"tldr": "机器学习很强", "tags": [], "body": ""}),
    ("同样的字划了两次各带批注：批注号接在一处后面", _HEAD + "## 摘要\n\n==算力==[^note-1]，又==算力==[^note-2]\n\n" + _TAIL
     + "\n[^note-1]: 一\n[^note-2]: 二\n", {"tldr": "算力涨了", "tags": [], "body": ""}),
    ("字只在链接地址、行内代码、批注号里：不往里划", _HEAD + "## 摘要\n\n==example==、==note==\n\n" + _TAIL,
     {"tldr": "看[链接](https://example.com)和`example`", "tags": [], "body": "![图](attachments/example.png)[^note-2]"}),
    ("链接地址里的跳过，后面正文字里的划上", _HEAD + "## 摘要\n\n==example==\n\n" + _TAIL,
     {"tldr": "[链接](https://example.com) 是 example", "tags": [], "body": ""}),
    ("同一批注号划了两次：不重复补", _HEAD + "## 摘要\n\n==算力==[^note-1]，又==算力==[^note-1]\n\n" + _TAIL
     + "\n[^note-1]: 一\n", {"tldr": "算力涨了", "tags": [], "body": ""}),
    ("第一处落在已有划线里：跳过，划后面那处", _HEAD + "## 摘要\n\n==甲乙==\n\n==乙==\n\n" + _TAIL,
     {"tldr": "甲乙，还有乙", "tags": [], "body": ""}),
    ("正文里有一行像批注脚注：以前的划线放在文末脚注前面", _HEAD + "## 摘要\n\n==旧==\n\n"
     + _TAIL.replace("。\n\n[阅读原文]", "。\n\n[^note-9]: 正文里碰巧这样写\n\n[阅读原文]") + "\n[^note-2]: 正文批注\n",
     {"tldr": "新", "tags": [], "body": ""}),
    # 只认整行的「## 摘要」「## 正文」（with_summary 的正则）：旧摘要里带「正文」字样的小标题、行中间的「## 正文」不当边界
    ("旧详细摘要里有「#### 正文解读」：整节换掉", _HEAD + "## 摘要\n\n旧的一句\n\n### 分段\n#### 正文解读：代理\n- 旧一条\n\n" + _TAIL,
     {"tldr": "新的一句", "tags": ["新"], "body": "### 要点\n- 新"}),
    ("旧摘要里有「## 正文解读」和行中间的「## 正文」：整节换掉",
     _HEAD + "## 摘要\n\n旧的一句\n\n## 正文解读\n- 见 x## 正文\n- 行尾 ## 正文\n\n" + _TAIL,
     {"tldr": "新的一句", "tags": [], "body": "- 新"}),
    ("「## 摘要」「## 正文」行尾有空格：照样整节换掉",
     _HEAD + "## 摘要  \n\n旧的一句\n\n" + _TAIL.replace("## 正文\n", "## 正文 \t\n"),
     {"tldr": "新的一句", "tags": [], "body": "- 新"}),
    ("「## 摘要」「## 正文」行是 CRLF：照样整节换掉",
     _HEAD + "## 摘要\r\n\r\n旧的一句\r\n\r\n## 正文\r\n\r\n正文。\r\n\r\n[阅读原文](https://e.com/a)\r\n",
     {"tldr": "新的一句", "tags": [], "body": "- 新"}),
    ("没有整行「## 正文」、旧摘要里有「#### 正文解读」：不写，报错",
     _HEAD + "## 摘要\n\n旧的一句\n\n#### 正文解读：代理\n- 旧一条\n\n## 正文：没有单独成行\n\n正文。\n",
     {"tldr": "新的一句", "tags": [], "body": "- 新"}),
    ("还没有摘要、正文里有文章自己的「## 摘要」：插在整行「## 正文」前面",
     _HEAD + "## 正文\n\n## 摘要\n\n论文自己的摘要。\n\n[阅读原文](https://e.com/a)\n",
     {"tldr": "新的一句", "tags": [], "body": "- 新"}),
]

SUMMARY_ERROR = "<没写：SummaryError>"


def _with_summary(text, s):
    """with_summary 的结果；抛 SummaryError 的记成 SUMMARY_ERROR（手机 withSummary 返回 nil 时探针也写这个）。"""
    try:
        return cc.with_summary(text, s)
    except cc.SummaryError:
        return SUMMARY_ERROR


def _refs_and_marks(an, text):
    """划过的字的集合、挂在划线上的批注号的集合。"""
    ms = list(an.MARK_RE.finditer(text))
    return {m.group(1) for m in ms}, {r for m in ms for r in re.findall(r"\[\^note-\d+\]", m.group(2))}


def test_重写摘要_旧摘要里的划线和批注不丢():
    from core import annotations as an
    for name, text, s in SUMMARY_CASES:
        out = _with_summary(text, s)
        if out == SUMMARY_ERROR:
            continue
        assert _refs_and_marks(an, out) == _refs_and_marks(an, text), name   # 每处划的字、每个批注号都还挂在划线上
        assert "===" not in out, name
        assert an.note_defs(out) == an.note_defs(text), name            # 脚注不动
        assert an.reflection(out) == an.reflection(text), name
        assert cc.body_of(out) == cc.body_of(text), name                # 正文不动
        assert f"\n## 摘要\n\n{s['tldr']}\n" in out or "==" in out.split("## 正文")[0], name
    text, s = SUMMARY_CASES[1][1:]
    out = cc.with_summary(text, s)
    assert out.endswith("[阅读原文](https://e.com/a)\n\n## 以前的划线\n\n重新生成后原文里找不到这几处了，批注还在。\n\n"
                        "- ==旧摘要划的==[^note-1]\n- ==另一处==\n\n## 读后感\n\n想法\n\n[^note-1]: 摘要批注\n[^note-2]: 正文批注\n")
    assert "## 摘要\n\n新的一句\n\n- 新要点\n\n## 正文" in out
    n = an.reading_note(out)
    assert [(it["section"], it["mark"], it["notes"]) for it in n["items"]] == [
        ("", "正文划的", ["正文批注"]), ("以前的划线", "旧摘要划的", ["摘要批注"]), ("以前的划线", "另一处", [])]
    text, s = SUMMARY_CASES[2][1:]
    assert "## 摘要\n\n==算力涨价==[^note-1]了\n\n- 算力涨价的原因\n\n## 正文" in cc.with_summary(text, s)
    text, s = SUMMARY_CASES[0][1:]   # 没划线的：和以前一样
    assert cc.with_summary(text, s) == (text.replace('tags: ["旧"]\ntldr: "旧的一句"', 'tags: ["新"]\ntldr: "新的一句"')
                                        .replace("旧的一句\n\n- 要点", "新的一句\n\n- 新要点"))
    got = {name: _with_summary(text, s) for name, text, s in SUMMARY_CASES}
    carried = "## 以前的划线\n\n重新生成后原文里找不到这几处了，批注还在。\n\n"
    out = got["挨着的两处划线：后一处挨着前一处的等号，放进以前的划线"]
    assert "## 摘要\n\n==机器==学习很强\n\n" in out and out.endswith(carried + "- ==学习==\n")
    assert "## 摘要\n\n==算力==[^note-1][^note-2]涨了\n\n" in got["同样的字划了两次各带批注：批注号接在一处后面"]
    out = got["字只在链接地址、行内代码、批注号里：不往里划"]
    assert "看[链接](https://example.com)和`example`\n\n![图](attachments/example.png)[^note-2]\n\n" in out
    assert out.endswith(carried + "- ==example==\n- ==note==\n")
    assert "[链接](https://example.com) 是 ==example==\n" in got["链接地址里的跳过，后面正文字里的划上"]
    assert "## 摘要\n\n==算力==[^note-1]涨了\n\n" in got["同一批注号划了两次：不重复补"]
    assert "## 摘要\n\n==甲乙==，还有==乙==\n\n" in got["第一处落在已有划线里：跳过，划后面那处"]
    assert got["正文里有一行像批注脚注：以前的划线放在文末脚注前面"].endswith(
        "[^note-9]: 正文里碰巧这样写\n\n[阅读原文](https://e.com/a)\n\n" + carried + "- ==旧==\n\n[^note-2]: 正文批注\n")


def test_重写摘要_只认整行的摘要和正文():
    """摘要里含「## 正文」几个字的行不当边界：旧摘要整节换掉，不留半截，正文不动；「## 摘要」「## 正文」行尾的空白、\r 不影响。
    有「## 摘要」却没有整行「## 正文」的不写（抛 SummaryError），不会多出一节摘要。"""
    for name in ("旧详细摘要里有「#### 正文解读」：整节换掉", "旧摘要里有「## 正文解读」和行中间的「## 正文」：整节换掉"):
        text, s = next(c[1:] for c in SUMMARY_CASES if c[0] == name)
        out = cc.with_summary(text, s)
        assert re.findall(r"(?m)^## .*", out) == ["## 摘要", "## 正文"], name
        assert "旧" not in out.split("## 正文\n")[0].split("## 摘要\n")[1], name
        assert out.endswith(_TAIL) and cc.body_of(out) == cc.body_of(text), name
    case = {c[0]: c[1:] for c in SUMMARY_CASES}
    for name in ("「## 摘要」「## 正文」行尾有空格：照样整节换掉", "「## 摘要」「## 正文」行是 CRLF：照样整节换掉"):
        text, s = case[name]
        out = cc.with_summary(text, s)
        assert len(re.findall(r"(?m)^## 摘要", out)) == 1 and "旧的一句" not in out.split("---", 2)[2], name
        assert "## 摘要\n\n新的一句\n\n- 新\n\n## 正文" in out, name
        assert out[out.index("## 正文"):] == text[text.index("## 正文"):], name   # 正文一节一字不动
    text, s = case["没有整行「## 正文」、旧摘要里有「#### 正文解读」：不写，报错"]
    with pytest.raises(cc.SummaryError):
        cc.with_summary(text, s)
    text, s = case["还没有摘要、正文里有文章自己的「## 摘要」：插在整行「## 正文」前面"]
    out = cc.with_summary(text, s)
    assert re.findall(r"(?m)^## .*", out) == ["## 摘要", "## 正文", "## 摘要"]
    assert "# x\n\n## 摘要\n\n新的一句\n\n- 新\n\n## 正文\n\n## 摘要\n\n论文自己的摘要。" in out


def test_重写摘要_手机和电脑一字不差(tmp_path):
    """DocEdit.withSummary 连同它后面的 carrySummaryMarks、withCarried 原样抽出来，和 MarkRule.swift、
    DocEdit.reflectionRange 一起用 swiftc 编出来，跑同一张表。"""
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    src = _swift("DocEdits.swift")

    def fn(name, nxt):
        a = src.index(name)
        return src[a:src.index(nxt, a)]
    main = r'''
import Foundation
enum RX { static func re(_ p: String) -> NSRegularExpression { try! NSRegularExpression(pattern: p) } }
enum Clips {
    struct Summary { var tldr: String; var tags: [String]; var body: String; var title = ""; var model = "" }
    static func yaml(_ s: String) -> String {
        let data = (try? JSONSerialization.data(withJSONObject: s, options: [.fragmentsAllowed, .withoutEscapingSlashes])) ?? Data("\"\"".utf8)
        return String(decoding: data, as: UTF8.self)
    }
}
enum DocEdit {
''' + fn("    static func withSummary", "    /// 复盘末尾接一段追问") + fn("    static func reflectionRange", "    /// 改一条批注") + r'''
}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String: Any]]
let out = input.map { c -> String in
    let s = c["s"] as! [String: Any]
    return DocEdit.withSummary(c["text"] as! String, Clips.Summary(tldr: s["tldr"] as! String, tags: s["tags"] as! [String], body: s["body"] as! String))
        ?? "<没写：SummaryError>"
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''
    (tmp_path / "main.swift").write_text(main, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), os.path.join(IOS, "MarkRule.swift"), str(tmp_path / "main.swift")],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], input=json.dumps([{"text": t, "s": s} for _, t, s in SUMMARY_CASES]),
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    for (name, text, s), got in zip(SUMMARY_CASES, json.loads(run.stdout)):
        assert got == _with_summary(text, s), name


# ---------------------------------------------------------------- 摘要三档：简短、标准、详细；重写摘要提一档

def test_summary_level_one_rule_for_all_documents():
    """剪藏、信息文章、论文共用 summary_level：文章按字数定档，重写提一档，详细封顶；论文固定详细。"""
    n = cc.GUIDE_MIN_CHARS
    assert [cc.summary_level(c) for c in (0, n, n + 1, 10 ** 6)] == [cc.BRIEF, cc.BRIEF, cc.STANDARD, cc.STANDARD]
    assert [cc.summary_level(c, rewrite=True) for c in (0, n, n + 1, 10 ** 6)] == \
        [cc.STANDARD, cc.STANDARD, cc.DETAILED, cc.DETAILED]
    assert all(cc.summary_level(c, rewrite=r, paper=True) == cc.DETAILED for c in (0, n + 1) for r in (False, True))


def test_summary_level_same_on_phone():
    """手机 Clips.summaryLevel 的写法跟电脑一一对应（Clips.swift 依赖多，不单独编，按原文核对）。"""
    src = _swift("Clips.swift")
    assert "static func summaryLevel(chars: Int, rewrite: Bool = false, paper: Bool = false) -> Int {\n" \
           "        if paper { return detailed }\n" \
           "        let level = chars > guideMinChars ? standard : brief\n" \
           "        return rewrite ? min(level + 1, detailed) : level\n    }" in src
    assert "let level = summaryLevel(chars: levelChars(text), rewrite: rewrite, paper: paper)" in src
    # 标准、详细都按导读解析（「### 」「#### 」小标题留着）；论文不用 deepPrompt；详细档提示词没有按字数换的占位符
    assert "let guide = level != brief" in src
    assert "let deep = level == detailed && !paper" in src
    assert f'static let translationQuote = #"{cc._CJK_QUOTE_RE.pattern}"#' in src
    assert "let template = paper ? paperPrompt : deep ? deepPrompt : level == standard ? guidePrompt : summaryPrompt" in src
    assert "maxTokens: paper ? 4000 : deep ? 8000 : guide ? 3000 : 1500" in src
    # 手机的「重写摘要」：剪藏、信息文章、论文同一个调用，只传 rewrite，不按路径分档
    shell = open(os.path.join(IOS, "ReaderShell.swift"), encoding="utf-8").read()
    assert "let isPaper = PathRules.clipFolderOf(path) == PathRules.paperFolder" in shell
    assert "Clips.summarize(article, existingTags: used, config: c, paper: isPaper, rewrite: !first)" in shell
    assert "let first = Clips.lacksSummary(text)" in shell
    # 重写摘要的正文跟电脑 body_of 一样取（translatable：到「[阅读原文]」为止，读后感、批注定义不算），不是「## 正文」后面整段
    resum = shell[shell.index("private func resummarize()"):shell.index("static func isLeadBlock(")]
    assert "let body = Self.translatable(text, paper: PathRules.isPaper(path)) ?? text" in resum
    assert "markdown: body" in resum and 'RX.first(#"(?s)\\n## 正文\\n(.*)"#' not in resum



def _level_case(body, tail=""):
    head = '---\ntitle: "A"\nsource: "S"\nurl: "https://example.com/a"\n---\n\n# A\n\n## 摘要\n\n旧\n\n## 正文\n\n'
    return head + body + "\n\n[阅读原文](https://example.com/a)\n" + tail


def test_level_chars_same_on_phone(tmp_path):
    """手机「重写摘要」定档的字数：ReaderShell.translatable 取正文、Clips.summarize 去图片和多余空行、Clips.levelChars
    去译文按码点数，原样抽出来用 swiftc 编，跟电脑 level_chars(_summary_text(body_of(…))) 对同一批文件逐个核对。"""
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    from tests.test_clip_capture import REFLECTION, TRANSLATED_BODY
    clips_src, shell = _swift("Clips.swift"), _swift("ReaderShell.swift")

    def fn(src, name, nxt):
        a = src.index(name)
        return src[a:src.index(nxt, a)]
    strip = re.search(r"\n( *var text = a\.markdown\.replacingOccurrences.*\n *text = text\.replacingOccurrences\(of: #\"\\n\{3,\}\"#.*\n)",
                      clips_src).group(1).replace("a.markdown", "markdown")
    main = (
        "import Foundation\n"
        "enum RX {\n"
        "    static func first(_ p: String, _ s: String) -> String? {\n"
        "        let ns = s as NSString\n"
        "        guard let m = try! NSRegularExpression(pattern: p).firstMatch(in: s, range: NSRange(location: 0, length: ns.length)) "
        "else { return nil }\n"
        "        return ns.substring(with: m.range(at: m.numberOfRanges > 1 ? 1 : 0))\n"
        "    }\n"
        "}\n"
        "enum PaperRead { static func beforeFollowUp(_ s: String) -> String { s } }\n"
        "enum Clips {\n" + fn(clips_src, "    static let translationQuote", "    /// 不写摘要的两种") + "}\n"
        "enum Shell {\n" + fn(shell, "    private static func translatable", "    private func translate()").replace("private static", "static")
        + "}\n"
        "func chars(_ file: String) -> Int {\n"
        "    let markdown = Shell.translatable(file, paper: false) ?? file\n" + strip +
        "    return Clips.levelChars(text)\n"
        "}\n"
        "let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]\n"
        "print(String(data: try! JSONSerialization.data(withJSONObject: input.map(chars)), encoding: .utf8)!)\n")
    (tmp_path / "main.swift").write_text(main, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), str(tmp_path / "main.swift")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    cases = [
        _level_case(TRANSLATED_BODY, "\n" + REFLECTION + "\n"),                       # 4000 字英文 + 逐段译文 + 读后感
        _level_case("Plain English paragraph without any translation at all.\n\n> An English quote stays."),
        _level_case("Para one is English.\n\n> 第一段译文\n\n![图](attachments/a.png)\n\n\n\nPara two.\n\n> 第二段"),
        _level_case("Emoji 😀 and 𠀀 count as one each.\n\n> 带表情的译文 😀"),
        _level_case("> 第一行就是译文\n\nThen English.\n\n>  两个空格也算"),
        _level_case("中文正文本身就有引用：\n\n> 这一句是中文引用，没有外文段，不去掉"),
        _level_case("Para one.\n\n> 末段译文\n![图](a.png)"),                         # 去图后末尾多一个换行：两边都不去
        _level_case("Para one.\n\n> 末段译文\n"),
        _level_case("纯中文文章。\n\n> 引一句中文\n\n又一段中文，提到 GPT 也不算外文段。\n\n> 再引一句"),
    ]
    run = subprocess.run([str(exe)], input=json.dumps(cases), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    want = [cc.level_chars(cc._summary_text({"markdown": cc.body_of(t)})) for t in cases]
    assert json.loads(run.stdout) == want
    assert want[0] == len("\n\n".join(p for p in TRANSLATED_BODY.split("\n\n") if not p.startswith("> ")))
    assert cc.summary_level(want[0], rewrite=True) == cc.STANDARD
    # 纯中文文章的「> 中文」引用不去；有外文段的才去
    assert want[5] == len(cc.body_of(cases[5])) and want[8] == len(cc.body_of(cases[8]))
    assert want[2] < len(cc._summary_text({"markdown": cc.body_of(cases[2])}))


def test_rewrite_moves_up_one_level():
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return DEEP_RAW if "### 值得记下的原文" in prompt else GUIDE_RAW if "### 这篇在讲什么" in prompt else "TLDR: 短\n- 要点"

    short, long = _article(cc.GUIDE_MIN_CHARS), _article(cc.GUIDE_MIN_CHARS + 1)
    cc.summarize(short, [], ask, rewrite=True)    # 简短 → 标准
    cc.summarize(long, [], ask, rewrite=True)     # 标准 → 详细
    assert seen[0][0].startswith("你是资讯编辑。下面是我收藏的一篇长文章的正文（网页抓取，可能夹杂少量噪音）。只根据正文写导读")
    assert seen[0][1]["max_tokens"] == 3000
    assert seen[1][0] == cc.DEEP_PROMPT.replace("{source}", "Example").replace("{title}", "A: b/c?") \
        .replace("{existing}", "").replace("{text}", "字" * (cc.GUIDE_MIN_CHARS + 1))
    assert seen[1][1]["max_tokens"] == 8000 and seen[1][1]["timeout"] == 300
    # 详细摘要按导读解析：「#### 」分段小标题留在 body 里
    deep = cc.summarize(long, [], ask, rewrite=True)
    assert "#### 正文解读：代理成为新用户" in deep["body"] and "### 核心观点" in deep["body"]
    # 正文里碰巧有「{points}」「{existing}」：原样留着
    odd = dict(ARTICLE, markdown="{points} " + "字" * cc.GUIDE_MIN_CHARS)
    assert '"""\n{points} 字' in cc.summary_prompt(odd, [], rewrite=True)
    # 不重写：照抓取时的档，一个字都没变
    assert cc.summary_prompt(short, []) == cc.SUMMARY_PROMPT.replace("{source}", "Example").replace("{title}", "A: b/c?") \
        .replace("{existing}", "").replace("{text}", "字" * cc.GUIDE_MIN_CHARS)
    assert cc.summary_prompt(long, []).startswith("你是资讯编辑。下面是我收藏的一篇长文章的正文（网页抓取，可能夹杂少量噪音）。只根据正文写导读")


def test_rewrite_translated_article_is_standard():
    """约 4000 字英文、逐段带「> 中文」译文的正文：summarize(rewrite=True) 只定一次档，提示词、max_tokens 都是标准档；
    译文算进去就会是详细档（8000）。"""
    from tests.test_clip_capture import TRANSLATED_BODY
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return GUIDE_RAW
    assert len(cc._summary_text({"markdown": TRANSLATED_BODY})) > cc.GUIDE_MIN_CHARS
    s = cc.summarize(dict(ARTICLE, markdown=TRANSLATED_BODY), [], ask, rewrite=True)
    assert seen[0][1]["max_tokens"] == 3000 and seen[0][1]["timeout"] == 180
    assert "### 这篇在讲什么" in seen[0][0] and "### 局限与未解决的问题" not in seen[0][0]
    assert s["body"].startswith("### 这篇在讲什么")
    # summary_prompt 收到调用方定好的档就用它，不再自己算
    assert cc.summary_prompt(dict(ARTICLE, markdown="短"), [], level=cc.STANDARD).startswith(
        "你是资讯编辑。下面是我收藏的一篇长文章的正文（网页抓取，可能夹杂少量噪音）。只根据正文写导读")


def test_paper_rewrite_keeps_paper_prompt():
    for r in (False, True):
        for md in ("很短。", "字" * 20000):
            p = cc.summary_prompt(dict(ARTICLE, markdown=md), [], paper=True, rewrite=r)
            assert p.startswith("你是资讯编辑。下面是我收藏的一篇论文")


def test_deep_prompt_has_no_podcast_words():
    for w in ("本期", "嘉宾", "主持", "对谈", "说话人", "时间戳", "这一期", "节目"):
        assert w not in cc.DEEP_PROMPT and w not in DEEP_RAW, w
    # 引导语、转述套话：只在「不要写」那两句里列出，提示词别处和夹具里都没有
    ban1 = "不要写「作者认为」「作者提出」「作者说」「作者承认」「文章指出」「文中提到」「这篇文章」「本文」这类引导语和转述套话"
    ban2 = "也不要写「文章的主线是」「文章承认」「文中说」"
    ban3 = "不要用「文章承认」「作者坦言」开头"
    ban4 = "例：不写「作者认为速度要以天计」，写"
    ban5 = "（用人名或公司名，不用「作者」）"
    for b in (ban1, ban2, ban3, ban4):
        assert cc.DEEP_PROMPT.count(b) == 1, b
    rest = cc.DEEP_PROMPT
    for b in (ban1, ban2, ban3, ban4, ban5):
        rest = rest.replace(b, "")
    for w in ("作者认为", "文章指出", "文中提到", "这篇文章", "本文", "文章提到", "文章自己提到", "文章没提", "文章里没有"):
        assert w not in rest and w not in DEEP_RAW, w
    heads = ("### 这篇在讲什么", "### 核心观点", "### 关键数据和例子", "### 值得记下的原文", "### 局限与争议")
    for h in heads:
        assert h in cc.DEEP_PROMPT
    assert re.findall(r"(?m)^#+ .*", cc.DEEP_PROMPT) == list(heads)
    for h in ("### 分段", "#### 段落标题", "### 作者的观点与论据", "### 不同观点和争议", "### 要点", "### 局限与未解决的问题"):
        assert h not in cc.DEEP_PROMPT
    assert cc.DEEP_PROMPT.count("{existing}") == 1 and cc.DEEP_PROMPT.index("{existing}") < cc.DEEP_PROMPT.index("正文：")


class _Ask:
    """记下每次调用的假 ask；quality 是一个带标记的另一个函数。"""
    def __init__(self, with_quality=True):
        self.calls = []
        if with_quality:
            self.quality = self._make("quality")

    def _make(self, name):
        def f(prompt, max_tokens=4000, timeout=600, images=None):
            self.calls.append((name, prompt, max_tokens, timeout))
            return GUIDE_RAW
        return f

    def __call__(self, prompt, max_tokens=4000, timeout=600, images=None):
        self.calls.append(("daily", prompt, max_tokens, timeout))
        return GUIDE_RAW


def test_summarize_uses_quality_model_only_on_rewrite():
    """按「是不是重写摘要」选模型，不按档位：rewrite=True 用 ask.quality（文章简短→标准、标准→详细，论文），
    其余（新收、批量、补摘要，任何档位，论文新收的详细档也算）用 ask 本身。"""
    short, long = _article(cc.GUIDE_MIN_CHARS), _article(cc.GUIDE_MIN_CHARS + 1)
    for art, kw, level_mark in ((short, {}, "简短"), (long, {}, "标准"), (long, {"paper": True}, "论文详细")):
        ask = _Ask()
        cc.summarize(art, [], ask, **kw)
        assert [c[0] for c in ask.calls] == ["daily"], level_mark
    for art, kw, level_mark in ((short, {}, "简短→标准"), (long, {}, "标准→详细"), (short, {"paper": True}, "论文")):
        ask = _Ask()
        cc.summarize(art, [], ask, rewrite=True, **kw)
        assert [c[0] for c in ask.calls] == ["quality"], level_mark
    ask = _Ask()
    cc.summarize(long, [], ask, rewrite=True)
    assert ask.calls[-1][1].startswith("你是资讯编辑") and "### 值得记下的原文" in ask.calls[-1][1]
    assert ask.calls[-1][2] == 8000 and ask.calls[-1][3] == 300


def test_summarize_detailed_without_quality_attribute():
    ask = _Ask(with_quality=False)
    s = cc.summarize(_article(cc.GUIDE_MIN_CHARS + 1), [], ask, rewrite=True)
    assert [c[0] for c in ask.calls] == ["daily"] and s["body"]
    plain = []
    cc.summarize(_article(cc.GUIDE_MIN_CHARS + 1), [], lambda p, max_tokens, timeout, images: plain.append(p) or GUIDE_RAW, rewrite=True)
    assert len(plain) == 1


DEEP_RAW = """TLDR: AI 代理正在成为互联网的主要用户
TAGS: AI代理，B2A
### 这篇在讲什么
互联网的主要用户正在从人变成代理。
### 核心观点
**企业应把代理当客户。** Shopify 来自 AI 的流量同比增长 8 倍。
### 关键数据和例子
- Shopify 来自 AI 的流量同比增长 8 倍。
#### 正文解读：代理成为新用户
- 代理已占多数流量。
#### 摘要之外的数据
- GitHub 上 40% 的 PR 由代理起草。
## 局限与争议
- 分发机制还没成型。
---
### 值得记下的原文
- "The primary users of the Internet are no longer human."（互联网的主要用户已不再是人类。）—— Matthew Prince
### 正文
"""


def test_deep_summary_parse_and_replace_whole_section():
    """详细摘要按导读解析；写进文件后再重写，整节「## 摘要」换掉，正文不动；
    「#### 正文解读」这类含「## 正文」几个字的小标题不当边界。"""
    s = cc.parse_summary(DEEP_RAW, guide=True)
    assert s["tldr"] == "AI 代理正在成为互联网的主要用户" and s["tags"] == ["AI代理", "B2A"]
    assert "#### 正文解读：代理成为新用户" in s["body"] and "### 局限与争议" in s["body"]
    assert "**正文**" in s["body"] and "---" not in s["body"]
    assert "\n## " not in "\n" + s["body"]
    d = date(2026, 11, 9)
    text = cc.render(ARTICLE, "", {"tldr": "旧", "tags": ["旧"], "body": "- 旧要点"}, d)
    once = cc.with_summary(text, s)
    assert re.findall(r"(?m)^## .*", once) == ["## 摘要", "## 正文"]
    assert "## 摘要\n\nAI 代理正在成为互联网的主要用户\n\n### 这篇在讲什么\n" in once and "旧要点" not in once
    assert cc.body_of(once) == cc.body_of(text)
    twice = cc.with_summary(once, dict(s, tldr="新的一句", body="### 要点\n- 新"))
    assert re.findall(r"(?m)^## .*", twice) == ["## 摘要", "## 正文"]
    assert "## 摘要\n\n新的一句\n\n### 要点\n- 新\n\n## 正文\n" in twice
    assert "正文解读" not in twice and "GitHub" not in twice, "旧摘要整节换掉，不留半截"
    assert cc.body_of(twice) == cc.body_of(text)


def test_deep_summary_keeps_marks():
    """重写成详细摘要：旧摘要里的划线新摘要里还有同样的字就原处划上，没有的进「以前的划线」，批注号跟着。"""
    s = cc.parse_summary(DEEP_RAW, guide=True)
    text = cc.render(ARTICLE, "", {"tldr": "旧", "tags": [], "body": "- ==代理已占多数流量==[^note-1]\n- ==找不到的字==[^note-2]"},
                     date(2026, 11, 9))
    text += "\n[^note-1]: 批注一\n[^note-2]: 批注二\n"
    out = cc.with_summary(text, s)
    assert "- ==代理已占多数流量==[^note-1]" in out
    assert "==找不到的字==[^note-2]" in out and out.count("[^note-2]") == 2
    assert re.findall(r"(?m)^## (摘要|正文)$", out) == ["摘要", "正文"]


def test_deep_summary_on_phone_headings_and_fold(tmp_path):
    """手机阅读页 Markdown.parse 认「#### 」是四级标题；guideRange 对详细摘要和标准档一样折起整节「## 摘要」，
    到「## 正文」为止（「#### 正文解读」不算边界）；简短档没有「### 」小标题，不折。parse、guideRange 原样摘出来用 swiftc 编。"""
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    from tests.test_mark_run import _chunk
    md = _swift("Markdown.swift")
    main = ("import Foundation\n" + _chunk(md, "enum MDBlock: Hashable {") + "\n"
            "enum MarkAnchor { static func blank(_ raw: String) -> Bool { raw.trimmingCharacters(in: .whitespaces).isEmpty } }\n"
            "enum Markdown {\n" + "\n".join(_chunk(md, s) for s in (
                "static func parse(", "static func captions(", "static func subheading(", "static func unmarked(", "static func cells(",
                "static func guideRange(")) + "\n}\n"
            "let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]\n"
            "let out: [[String: Any]] = input.map { text in\n"
            "    let blocks = Markdown.parse(text)\n"
            "    let heads: [[Any]] = blocks.enumerated().compactMap { i, b in\n"
            "        if case .heading(let l, let t) = b { return [i, l, t] } else { return nil } }\n"
            "    let g = Markdown.guideRange(blocks)\n"
            "    return [\"heads\": heads, \"guide\": g.map { [$0.lowerBound, $0.upperBound] } ?? []]\n"
            "}\n"
            "print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)\n")
    (tmp_path / "main.swift").write_text(main, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), os.path.join(IOS, "MarkRule.swift"), str(tmp_path / "main.swift")],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    body = "First paragraph in English here.\n\n> 第一段译文。\n\n## Section\n\nSecond paragraph.\n\n> 第二段译文。"
    base = cc.render(dict(ARTICLE, markdown=body), "", {"tldr": "旧", "tags": [], "body": "- 旧"}, date(2026, 11, 9))
    files = {"详细": cc.with_summary(base, cc.parse_summary(DEEP_RAW, guide=True)),
             "标准": cc.with_summary(base, cc.parse_summary(GUIDE_RAW, guide=True)),
             "简短": cc.with_summary(base, cc.parse_summary("TLDR: 一句话\nTAGS: x\n- 要点一\n- 要点二"))}
    run = subprocess.run([str(exe)], input=json.dumps(list(files.values())), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    got = dict(zip(files, json.loads(run.stdout)))
    for name in ("详细", "标准"):
        heads = got[name]["heads"]
        summary = next(i for i, l, t in heads if (l, t) == (2, "摘要"))
        body_at = next(i for i, l, t in heads if (l, t) == (2, "正文"))
        assert got[name]["guide"] == [summary, body_at], name   # 整节摘要折起来，到「## 正文」为止
    deep = [(l, t) for _, l, t in got["详细"]["heads"]]
    assert (4, "正文解读：代理成为新用户") in deep and (4, "摘要之外的数据") in deep
    assert (3, "核心观点") in deep and (3, "关键数据和例子") in deep
    assert [t for l, t in deep if l <= 2] == ["A: b/c?", "摘要", "正文", "Section"]
    assert got["简短"]["guide"] == []


def test_译文跟原文一样的署名_再补译不再叠一行():
    """12-06：署名「– Devon Eriksen」译出来没有汉字，每补译一次就多一行「> – Devon Eriksen」，叠到 8 行。"""
    md = "A long English paragraph about agency and acting without permission.\n\n– Devon Eriksen"

    def ask(prompt, **kw):
        body = prompt.split("===== 原文 =====")[1]
        out = []
        for n, src in re.findall(r"^\[(\d+)\] (.*)$", body, re.M):
            out.append(f"[{n}] ——Devon Eriksen" if "Devon" in src else f"[{n}] 关于能动性的一段。")
        return "\n".join(out)

    once, missed = cc.translate(md, ask)
    assert missed == 0 and once.count("Devon Eriksen") == 2
    sent = []
    twice, _ = cc.translate(once, lambda p, **kw: sent.append(p) or "")
    assert twice == once and not sent                    # 都有译文了：不调模型、不加行


def test_以前叠出来的重复署名_原样留着_不再翻译():
    md = ("Some English paragraph that is long enough to need a translation here.\n\n> 一段译文\n\n"
          "– Devon Eriksen\n\n> – Devon Eriksen\n\n> – Devon Eriksen\n\n> ——Devon Eriksen")
    sent = []
    out, missed = cc.translate(md, lambda p, **kw: sent.append(p) or "")
    assert out == md and missed == 0 and not sent


def test_段落后面真正的英文引用_照样翻译():
    md = "We asked the founder about it.\n\n> Agency is the tendency to act rather than wait."
    sent = []

    def ask(prompt, **kw):
        sent.append(prompt)
        return "\n".join(f"[{n}] 译文{n}" for n in re.findall(r"^\[(\d+)\]", prompt.split("===== 原文 =====")[1], re.M))

    out, missed = cc.translate(md, ask)
    assert missed == 0 and "Agency is the tendency" in sent[0] and out.count("> 译文") == 2


def test_只有一行旧重复_也不送去翻译():
    """原段、一行译文、一行旧重复：重复那行不能当成要翻译的新段落。"""
    md = ("A long English paragraph about agency and acting without permission.\n\n> 关于能动性的一段。\n\n"
          "– Devon Eriksen\n\n> ——Devon Eriksen\n\n> – Devon Eriksen")
    sent = []
    out, missed = cc.translate(md, lambda p, **kw: sent.append(p) or "")
    assert out == md and missed == 0 and not sent


def test_带汉字的重复译文_原样留着_不再翻译():
    """12-06：两篇论文的参考文献，同一段中文译文连着出现两三遍；补译时第二遍被当成新段落送去翻译，又叠一遍。"""
    md = ("Reynolds, R. et al. A systematic review of chronic disease management.\n\n"
          "> Reynolds, R. 等. A systematic review of chronic disease management. 载于期刊。\n\n"
          "> Reynolds, R. 等. A systematic review of chronic disease management. 载于期刊。\n\n"
          "> Reynolds, R. 等. A systematic review of chronic disease management. 载于期刊。")
    sent = []
    out, missed = cc.translate(md, lambda p, **kw: sent.append(p) or "")
    assert out == md and missed == 0 and not sent
    assert [bool(p.get("dup_of")) for p in cc._pieces(md)] == [False, True, True]


def test_重复译文只差粗斜体_也算重复():
    # 原文的「In:」译成「载于」：只比字母对不上，要靠跟译文比
    md = ("B. Wernerfelt. A resource-based view of the firm. In: Strategic Management Journal, 1984.\n\n"
          "> B. Wernerfelt. A resource-based view of the firm. 载于Strategic Management Journal，1984年。\n\n"
          "> B. Wernerfelt. A resource-based view of the firm. 载于***Strategic Management Journal***，1984年。")
    sent = []
    out, missed = cc.translate(md, lambda p, **kw: sent.append(p) or "")
    assert out == md and missed == 0 and not sent


def test_编号开头的原文_译文叠出来的重复_不再翻译():
    """原文「33. 34. …」开头被当成列表编号，source 去掉了「33. 」，译文带着，以前比不上。"""
    md = ("33. 34. 35. Almond, S. et al. Safety netting in primary care. Br. J. Gen. Pract. 59 (2009).\n\n"
          "> 33. 34. 35. Almond, S. et al. Safety netting in primary care. Br. J. Gen. Pract. 59 (2009).\n\n"
          "> 33. 34. 35. Almond, S. et al. Safety netting in primary care. Br. J. Gen. Pract. 59 (2009).")
    sent = []
    out, missed = cc.translate(md, lambda p, **kw: sent.append(p) or "")
    assert out == md and missed == 0 and not sent
    ps = cc._pieces(md)
    assert ps[0].get("translated") and [bool(p.get("dup_of")) for p in ps] == [False, True]


def test_中文文章里英文字母相同的两段引语_不算重复():
    """12-06 误报：两段不同的中文引语只有「Facebook」一样，不能当成重复译文。"""
    md = ("Facebook ads are impulse ads, you see it and buy it.\n\n> Facebook广告本质上是冲动消费型的广告。\n\n"
          "> 对于Facebook来讲，这是很大的钱。")
    assert not any(p.get("dup_of") for p in cc._pieces(md))


def test_原文本身是引用_后面跟一样的译文_是一对不是重复():
    """原文就是引用的命令行（Vector Sets 那篇），译文照抄一遍：这是正常的一对，不标重复。"""
    md = ("The data model is the interesting part of vector sets.\n\n> 数据模型是向量集合最有意思的部分。\n\n"
          "> VADD mykey FP32 blob item1\n\n> VADD mykey FP32 blob item1")
    ps = cc._pieces(md)
    assert not any(p.get("dup_of") for p in ps)
    assert ps[-1]["original"] == "> VADD mykey FP32 blob item1" and ps[-1].get("translated")
