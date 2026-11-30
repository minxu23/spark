from core import annotations as an


OLD = """---
title: x
---

# 第一期

## 要点

算力会继续涨价，==这是第一句重点==[^note-1]。另外==第二句会被改掉的话==[^note-2]。

还有==原样不变的一句==。

## 读后感

值得再读。

[^note-1]: 同意
[^note-2]: 存疑
"""

NEW = """---
title: x
---

# 第一期

## 要点

算力会继续涨价，这是第一句重点。另外第二句换了说法。

还有原样不变的一句。
"""


def test_carry_over_keeps_marks_notes_and_reflection():
    out, moved = an.carry_over(OLD, NEW)
    assert "==这是第一句重点==[^note-1]" in out
    assert "==原样不变的一句==" in out
    # 找不到的划线进「以前的划线」，批注还挂着
    assert an.CARRIED_HEADING in out and "- ==第二句会被改掉的话==[^note-2]" in out
    assert an.reflection(out) == "值得再读。"
    assert an.note_defs(out) == {1: "同意", 2: "存疑"}
    n = an.reading_note(out)
    assert [it["notes"] for it in n["items"]] == [["同意"], [], ["存疑"]]
    assert moved == {}
    # 再生成一次也不会重复
    again, _ = an.carry_over(out, NEW)
    assert again.count("第二句会被改掉的话") == 1
    assert again.count("[^note-1]: 同意") == 1


def test_carry_over_uses_locate_for_reworded_marks():
    def locate(body, text):
        i = body.find("第二句换了说法")
        return (i, i + len("第二句换了说法")) if text.startswith("第二句") and i >= 0 else None
    out, moved = an.carry_over(OLD, NEW, locate=locate)
    assert "==第二句换了说法==[^note-2]" in out
    assert an.CARRIED_HEADING not in out
    assert moved == {"第二句会被改掉的话": "第二句换了说法"}


def test_carry_over_adds_note_refs_to_marks_the_caller_already_placed():
    placed = NEW.replace("第二句换了说法", "==第二句换了说法==")
    out, _ = an.carry_over(OLD, placed, renamed={"第二句会被改掉的话": "第二句换了说法"})
    assert "==第二句换了说法==[^note-2]" in out
    assert out.count("第二句换了说法") == 1


def test_carry_over_without_notes_returns_new_unchanged():
    assert an.carry_over(NEW, NEW + "x") == (NEW + "x", {})
    assert an.carry_over("", NEW) == (NEW, {})


def test_星标_没文件头的补上_取消后回原样():
    from core import annotations as a
    t = "# 标题\n\n正文"
    s = a.with_star(t, True)
    assert s == "---\nstarred: true\n---\n\n# 标题\n\n正文" and a.is_starred(s)
    assert a.with_star(s, False) == t
    f = "---\n节目: x\n---\n# T"
    assert a.with_star(f, True) == "---\n节目: x\nstarred: true\n---\n# T"
    assert a.with_star(a.with_star(f, True), False) == f
    assert not a.is_starred("# T\n\nstarred: true")   # 正文里的不算


def test_重新生成时星标留着():
    from core import annotations as a
    old = "---\n节目: x\nstarred: true\n---\n# 旧\n\n正文"
    assert a.is_starred(a.carry_over(old, "---\n节目: x\n---\n# 新")[0])
    assert a.carry_over(old, "# 新整理稿")[0].startswith("---\nstarred: true\n---\n\n# 新整理稿")
    assert not a.is_starred(a.carry_over("# 旧", "# 新")[0])


# ---- 「## 摘要」里的划线也算（剪藏、论文、剪藏格式的信息文章）。手机 ReadingNote.load 跑同一张表（tests/test_reading_notes_ios.py）

CLIP = """---
title: "x"
tldr: "一句话"
---

# x

- 来源：s

## 摘要

一句话，==摘要里划的==[^note-1]。

### 要点

- ==要点里划的==

## 正文

正文开头==正文里划的==[^note-2]。

### 第二节

==第二节划的==

[阅读原文](https://e.com/a)

## 读后感

想法

[^note-1]: 摘要批注
[^note-2]: 正文批注
"""

# (名字, 文件, 期望的 [(小节, 划的字, [批注])])
READING_CASES = [
    ("摘要和正文都有划线", CLIP,
     [("摘要", "摘要里划的", ["摘要批注"]), ("摘要", "要点里划的", []),
      ("", "正文里划的", ["正文批注"]), ("第二节", "第二节划的", [])]),
    ("摘要里没划线：和以前一样", CLIP.replace("==摘要里划的==[^note-1]", "摘要里划的").replace("==要点里划的==", "要点里划的"),
     [("", "正文里划的", ["正文批注"]), ("第二节", "第二节划的", [])]),
    ("没有摘要的剪藏", "---\ntitle: x\n---\n\n# x\n\n## 正文\n\n==甲==\n\n## 小节\n\n==乙==\n",
     [("", "甲", []), ("小节", "乙", [])]),
    ("正文里叫「摘要」的小标题不算摘要", "---\ntitle: x\n---\n\n# x\n\n- ==头里的==\n\n## 正文\n\n==甲==\n\n## 摘要\n\n==乙==\n",
     [("", "甲", []), ("摘要", "乙", [])]),
    ("没有正文一节的旧信息文章：整篇照旧", "# x\n\n## 小结\n\n==小结里的==\n\n## 原文\n\n==原文里的==\n",
     [("小结", "小结里的", []), ("原文", "原文里的", [])]),
    ("空摘要紧挨正文", "# x\n\n## 摘要\n## 正文\n\n==甲==\n", [("", "甲", [])]),
]


def test_摘要里的划线进读书笔记():
    for name, text, want in READING_CASES:
        got = [(it["section"], it["mark"], it["notes"]) for it in an.reading_note(text)["items"]]
        assert got == want, name


def test_摘要里没划线时读书笔记和复盘材料和以前一样():
    text = READING_CASES[1][1]
    n = an.reading_note(text)
    assert n["loose"] == ["摘要批注"]   # 摘要批注的号没挂在划线上
    md = an.note_markdown("x", "s", "", n)
    assert "### 摘要" not in md and md.index("> 正文里划的") < md.index("### 第二节")
    assert "我的划线和批注：\n- 正文里划的\n  批注：正文批注\n- 第二节划的" in an.prompt_lines(text)


def test_摘要里的划线在整理成笔记时归在摘要小标题下():
    md = an.note_markdown("x", "s", "", an.reading_note(CLIP))
    assert "## 划线和批注\n\n### 摘要\n\n> 摘要里划的\n\n批注：摘要批注\n\n> 要点里划的\n\n> 正文里划的" in md
    assert "- 摘要里划的\n  批注：摘要批注" in an.prompt_lines(CLIP)


def test_重新生成_摘要里的划线接回新摘要_正文的留在正文():
    new = (CLIP.replace("==摘要里划的==[^note-1]", "摘要里划的").replace("==要点里划的==", "改写过的要点")
           .replace("==正文里划的==[^note-2]", "正文里划的").replace("==第二节划的==", "第二节划的")
           .replace("\n## 读后感\n\n想法\n\n[^note-1]: 摘要批注\n[^note-2]: 正文批注\n", ""))
    out, _ = an.carry_over(CLIP, new)
    assert "一句话，==摘要里划的==[^note-1]。" in out                       # 新摘要里找到的：原处划上，批注跟着
    assert "正文开头==正文里划的==[^note-2]。" in out and "\n==第二节划的==\n" in out
    assert "## 以前的划线\n\n重新生成后原文里找不到这几处了，批注还在。\n\n- ==要点里划的==\n" in out
    assert an.note_defs(out) == {1: "摘要批注", 2: "正文批注"} and an.reflection(out) == "想法"


def test_重新生成_正文里的划线不会被划到摘要里():
    old = "# x\n\n## 摘要\n\n算力\n\n## 正文\n\n说到==算力==[^note-1]。\n\n[^note-1]: 批注\n"
    new = "# x\n\n## 摘要\n\n算力很贵\n\n## 正文\n\n说到算力。\n"
    out, _ = an.carry_over(old, new)
    assert "## 摘要\n\n算力很贵\n" in out and "说到==算力==[^note-1]。" in out


def test_重新生成_摘要的划线新摘要里没有就到正文里找():
    old = "# x\n\n## 摘要\n\n==关键句==\n\n## 正文\n\n正文\n"
    out, _ = an.carry_over(old, "# x\n\n## 摘要\n\n新的\n\n## 正文\n\n这里有关键句。\n")
    assert "这里有==关键句==。" in out and "以前的划线" not in out


def test_重新生成_不写出四个等号_不划进链接地址_同字两处的批注号都挂上():
    old = "# x\n\n## 正文\n\n==机器==和==学习==，==example==，==算力==[^note-1]又==算力==[^note-2]\n\n[^note-1]: 一\n[^note-2]: 二\n"
    out, _ = an.carry_over(old, "# x\n\n## 正文\n\n机器学习，[链接](https://example.com)，算力\n")
    assert "==机器==学习，[链接](https://example.com)，==算力==[^note-1][^note-2]\n" in out
    assert "- ==学习==\n- ==example==\n" in out and "===" not in out
    assert an.note_defs(out) == {1: "一", 2: "二"}


def test_with_carried_放在读后感和脚注前面():
    t = "# x\n\n正文\n\n## 读后感\n\n想法\n\n[^note-1]: 批注\n"
    assert an.with_carried(t, ["- ==甲==[^note-1]"]) == (
        "# x\n\n正文\n\n## 以前的划线\n\n重新生成后原文里找不到这几处了，批注还在。\n\n- ==甲==[^note-1]\n\n## 读后感\n\n想法\n\n[^note-1]: 批注\n")
    assert an.with_carried("# x\n\n正文\n\n", ["- ==甲=="]).endswith(
        "正文\n\n## 以前的划线\n\n重新生成后原文里找不到这几处了，批注还在。\n\n- ==甲==\n")
    assert an.with_carried(t, []) == t
