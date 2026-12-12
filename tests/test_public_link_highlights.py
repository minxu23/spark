"""M8：划线整理成 {quote, before}，和服务器骨架的逐例对表（core 里的拷贝一变，这里就红）。"""
from __future__ import annotations

import pytest

from cloud.public import skeleton as sk
from core import public_highlights as hl

SAMPLES = [
    "# 标题\n\n普通的一段话，带标点！和 English words。\n",
    "---\ntitle: 带文件头\nurl: https://x.com/a\n---\n\n正文 [链接文字](https://example.com/very/long) 之后。\n",
    "图片 ![图](a.png) 和 [[wiki|别名]] 与 [[只有目标]] 脚注[^1]。\n\n[^1]: 脚注定义\n[x]: https://ref.example.com\n",
    "> [!note] 提示框\n> 里面的话\n\n```python\nprint('代码保留')\n```\n\n1. 第一条\n2) 第二条\n",
    "<b>标签</b>被去掉，实体 &amp; &lt; &#65; &unknown; 处理。<!-- 注释 -->\n",
    "全角ＡＢＣ１２３ 和 ①②，Ａ１ 的 NFKC。\n",
    "引用式 [文字][ref] 链接。\n\n[ref]: https://x.com\n",
]


@pytest.mark.parametrize("md", SAMPLES)
def test_骨架和服务器一致(md):
    assert hl.skeleton(md) == sk.build(md).text
    assert hl.fold(md) == sk.fold(md)
    assert hl.strip(md) == sk.strip(md)[0]


def test_基本_划线和前文():
    text = "第一句话。第二句话。==要划的字==后面还有。\n"
    out = hl.highlights_of(text)
    assert out == [{"quote": "要划的字", "before": hl.fold("第一句话第二句话")}]


def test_前文去掉划线记号和批注号():
    text = "甲乙丙==第一处==[^note-3]丁戊己==第二处==[^note-4]\n\n[^note-3]: x\n[^note-4]: y\n"
    out = hl.highlights_of(text)
    assert out[1]["before"] == hl.fold("甲乙丙第一处丁戊己")
    assert "note" not in out[1]["before"]


def test_前文最多四十个字符_取最后四十():
    text = "字" * 100 + "==划线文字==\n"
    out = hl.highlights_of(text)
    assert len(out[0]["before"]) == 40


def test_代码块里的等号不算划线():
    assert hl.highlights_of("```\n==代码里的==\n```\n正文==真划线==\n") == [
        {"quote": "真划线", "before": hl.fold("代码里的正文")}]   # 代码块里的字在云端骨架里留着


def test_太短的不要():
    assert hl.highlights_of("正文==字==后面==。。==\n") == []


def test_划线里有链接_只留文字():
    out = hl.highlights_of("前==看[这个](https://example.com/abc)吧==后\n")
    assert out[0]["quote"] == "看这个吧"


def test_相同的话出现在不同位置_前文不同_各算一条_上限两百():
    assert len(hl.highlights_of("==重复的话==\n" * 3)) == 3
    many = "".join(f"第{i}段内容==划线{i:04d}号==\n" for i in range(300))
    assert len(hl.highlights_of(many)) == 200


def test_指纹随正文版本和划线变化():
    a = hl.fingerprint("sha1", [{"quote": "甲乙", "before": ""}])
    assert a == hl.fingerprint("sha1", [{"quote": "甲乙", "before": ""}])
    assert a != hl.fingerprint("sha2", [{"quote": "甲乙", "before": ""}])
    assert a != hl.fingerprint("sha1", [{"quote": "甲乙丙", "before": ""}])
