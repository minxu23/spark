"""片头预告（cold open / teaser）：视频开头先放的一小段精彩剪辑，后面正文里还会再讲一遍。

传统新闻、访谈、很多播客都有。字幕里它排在最前面，整理稿和小结会把它当成正文（开篇就是半截对话）。
这里只认「开头几段的话，在 WINDOW 秒以后的正文里原样再出现」这一个信号：

- 在前 WINDOW 秒的段落里，逐段算「这一段的 N 词短语有多少在正文里出现过」（中文按字，N 取 10；别的语言按词，N 取 6）。
- 第一段必须命中（≥ HIT）。从头往后：命中的段（≥ HIT）算预告；没有可比内容的短段（不够 N 个词，如「[music]」「decades.」）夹在中间照算；
  碰到第一个几乎不命中的段（< MISS，通常是「欢迎来到…」「感谢你来」）就是预告结束。
- 至少两段命中才判定；判不出来返回 0，维持原样。宁可漏判，不能把正文吃掉。

2026-12-11 对笔记库 514 篇文字记录只读统计：55 篇判出预告（a16z、Training Data、All-In、硅谷101 等），
样本「Dario Amodei Is TIME’s 2026 Person of the Year」预告在 0:00–0:28。
用法见 apps/summit/pipeline.py：小结和整理稿不带预告；整理稿开头用引用块放预告原文。
"""
from __future__ import annotations

import re

WINDOW = 150     # 只看开头多少秒
HIT = 0.5        # 一段的短语命中比例达到这个，算预告里的话
MISS = 0.2       # 低于这个，算预告结束
MIN_BODY = 100   # 正文至少这么多词，才拿来比
_TOKEN = re.compile(r"[a-z0-9']+|[一-鿿]")
_MARK = re.compile(r"\[(?:music|applause|laughter)\]", re.I)


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _grams(tokens: list[str], n: int) -> list[tuple]:
    return [tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1)]


def detect(paragraphs: list[tuple[float, str]]) -> int:
    """开头有几段是片头预告；没有（或拿不准）返回 0。paragraphs：[(开始秒数, 文字)]。"""
    head = [i for i, (t, _) in enumerate(paragraphs) if t < WINDOW]
    if len(head) < 2 or len(head) == len(paragraphs):
        return 0
    body: list[str] = []
    for t, text in paragraphs:
        if t >= WINDOW:
            body += _tokens(_MARK.sub(" ", text))
    if len(body) < MIN_BODY:
        return 0
    sample = " ".join(text for _, text in paragraphs[:40])
    cjk = len(re.findall(r"[一-鿿]", sample)) > len(re.findall(r"[a-zA-Z]", sample))
    n = 10 if cjk else 6
    known = set(_grams(body, n))

    def share(text: str):
        g = _grams(_tokens(_MARK.sub(" ", text)), n)
        return sum(1 for x in g if x in known) / len(g) if g else None

    shares = [share(paragraphs[i][1]) for i in head]
    if shares[0] is None or shares[0] < HIT:
        return 0
    end, hits = 0, 0
    for k, s in enumerate(shares):
        if s is None:
            continue
        if s >= HIT:
            end, hits = k + 1, hits + 1
        elif s < MISS:
            break
    if hits < 2:
        return 0
    while end < len(head) and shares[end] is None:    # 紧跟的短尾巴（「decades.」「[music]」）也属于预告
        end += 1
    return end


def split(paragraphs: list[tuple[float, str]]) -> tuple[list[tuple[float, str]], list[tuple[float, str]]]:
    """(预告段, 正文段)。没有预告时预告段是空的。"""
    k = detect(paragraphs)
    return paragraphs[:k], paragraphs[k:]


def quote_block(teaser: list[tuple[float, str]], speakers: list[str] | None = None) -> str:
    """整理稿开头放的引用块：标明是片头预告，原文逐段列出。没有预告返回空串。"""
    lines = []
    for i, (_, text) in enumerate(teaser):
        text = re.sub(r"\s+", " ", _MARK.sub("", text)).strip()
        if not text:
            continue
        who = speakers[i] if speakers and i < len(speakers) and speakers[i] else ""
        lines.append(f"> {who}：{text}" if who else f"> {text}")
    if not lines:
        return ""
    return "> **片头预告**（视频开头的剪辑，下面正文里会再讲一遍）\n>\n" + "\n>\n".join(lines)
