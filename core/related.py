"""相关推荐：文末列出和这一篇主题接近的别的文章。纯计算，不读文件、不联网、不用 Flask。

电脑给每一篇算好，存进笔记库的 Spark/.related.json（core/related_store.py），手机和网页阅读器都只读那个文件；
手机端不再自己算，所以这里不必和 Swift 一比一对应。为了结果可重复，仍然：
- 分词只用 str.lower() 加两条规则（拉丁词、汉字二字组），不用 NFKC，不看系统语言。
- 累加浮点数时按键的字符顺序（sorted），不依赖字典的遍历顺序。
- 分数四舍五入到 6 位再比较，末位的浮点误差不会改变排序。

输入的一条（普通字典）：
    {"path", "title", "summary", "tags": [str], "type": clip|paper|track|episode|talk, "source",
     "date": "YYYY-MM-DD" 或 "", "body": 正文（可选，去掉文件头）}

做法：每篇在两个空间里各有一个「词 → 权重」的向量。
- 元信息空间：标签 > 标题、来源名 > 摘要。
- 正文空间：正文前 BODY_CHARS 个字符的词频（1 + ln 次数），再并进元信息空间里的非标签词（权重 W_BODY_META）。
每个空间各自丢掉太常见的词、乘 idf、算余弦；最终分 = 元信息余弦 + W_BODY_SCORE × 正文余弦。
只看标签、标题、摘要会漏掉跨语言的同一主题（中文剪藏讲一篇英文论文），正文能把它们接上。
倒排索引让排一篇时只看和它共享至少一个词的那些，不扫全库。
"""

from __future__ import annotations

import math
import re
from collections import Counter

# ---- 常量（在真实库 2951 篇上调过）

W_TAG = 3.0          # 标签的字段权重：标签是人或模型挑出来的主题，最可靠
W_TITLE = 2.0        # 标题词的权重
W_SOURCE = 2.0       # 来源名里的词（nber.org → nber）：让标题写着「【NBER】」的剪藏碰得到来源是 nber.org 的论文
W_SUMMARY = 1.0      # 摘要词的权重
SUMMARY_CHARS = 300  # 摘要只取前 300 个字符（字符，不是字节），后面的细节容易带偏主题
BODY_CHARS = 20000   # 正文只取前 20000 个字符
W_BODY_META = 2.0    # 元信息里的非标签词并进正文空间时的权重
W_BODY_SCORE = 2.0   # 最终分里正文余弦的倍数
COMMON_MIN = 5       # 一个词出现在不超过这么多篇里，不算太常见（小库里不能把词全丢光）
COMMON_RATIO = 0.2   # 出现在超过这个比例的篇里，算太常见；阈值 = max(COMMON_MIN, COMMON_RATIO × 总篇数)
MIN_SCORE = 0.15     # 最终分低于它的不推荐
PER_GROUP = 5        # 同一显示分组最多几条
PER_SOURCE = 3       # 同一来源（非空）最多几条
TOTAL = 10           # 一共最多几条
REASON_MAX = 3       # 「共同：」后面最多列几个词
SCORE_DIGITS = 6     # 分数保留的小数位

LATIN_RE = re.compile(r"[a-z0-9][a-z0-9+.\-]*")   # 拉丁词：字母数字开头，中间可带 + . -（c++、gpt-4.5）
CJK_FIRST, CJK_LAST = 0x4E00, 0x9FFF              # 汉字范围（U+4E00 到 U+9FFF）
CJK_RUN_RE = re.compile("[一-鿿]{2,}")    # 连续两个以上汉字
LATIN_MIN_LEN = 2         # 拉丁词至少 2 个字符
DIGITS_MIN_LEN = 4        # 纯数字的至少 4 位（年份算，「5」「30」不算）
SOURCE_SPLIT_RE = re.compile(r"[.\s/\-]+")
SOURCE_MIN_LEN = 3
SOURCE_STOP = frozenset({"com", "org", "net", "www", "pdf", "videos", "the"})

STOP = frozenset("""
the and for with that this from are was were how why what who when where which you your our its
not but can will would could should about into more most new than then them they their there
have has had been being also just over out all any one two use used using get gets via per
vs of to in on at by as is it be or an a we i do does did so if no et al
""".split())   # 常见英文虚词；一两个字母的本来就被长度规则挡掉，列在这里只为意思清楚

GROUPS = {"clip": "剪藏", "paper": "论文", "track": "信息", "episode": "节目", "talk": "节目"}


def tokens(text: str) -> list[str]:
    """先是拉丁词（按出现顺序），再是汉字二字组（按出现顺序）。"""
    low = text.lower()
    out: list[str] = []
    for m in LATIN_RE.finditer(low):
        t = m.group(0).rstrip(".-")
        if len(t) < LATIN_MIN_LEN or t in STOP:
            continue
        if t.isdigit() and len(t) < DIGITS_MIN_LEN:
            continue
        out.append(t)
    for m in CJK_RUN_RE.finditer(low):
        run = m.group(0)
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def source_tokens(source: str) -> list[str]:
    """来源名拆成词：按 . 空白 / - 切开，留 3 个字符以上、不是 com/org/www 这类的。不再过 tokens()。"""
    return [p for p in SOURCE_SPLIT_RE.split(source.lower()) if len(p) >= SOURCE_MIN_LEN and p not in SOURCE_STOP]


def tag_key(tag: str) -> str:
    return "#" + tag.strip().lower()


def features(item: dict) -> dict[str, float]:
    """元信息空间：「词 → 字段权重」。同一个词在几个字段里都有，取最大的权重。标签带 # 前缀，不会和正文词撞。"""
    f: dict[str, float] = {}

    def put(key: str, w: float) -> None:
        if w > f.get(key, 0.0):
            f[key] = w

    for t in item.get("tags") or []:
        if isinstance(t, str) and t.strip():
            put(tag_key(t), W_TAG)
    for t in tokens(item.get("title") or ""):
        put(t, W_TITLE)
    for t in source_tokens(item.get("source") or ""):
        put(t, W_SOURCE)
    for t in tokens((item.get("summary") or "")[:SUMMARY_CHARS]):
        put(t, W_SUMMARY)
    return f


_LOG1 = [0.0] + [1.0 + math.log(c) for c in range(1, 4096)]   # 1 + ln(次数) 查表


def body_features(item: dict, meta: dict[str, float]) -> dict[str, float]:
    """正文空间：正文前 BODY_CHARS 字符里每个词 1 + ln(次数)，再并进元信息里的非标签词（W_BODY_META，取大的）。"""
    log1 = _LOG1
    f = {k: log1[c] if c < 4096 else 1.0 + math.log(c)
         for k, c in Counter(tokens((item.get("body") or "")[:BODY_CHARS])).items()}
    for k in meta:
        if k[0] != "#" and W_BODY_META > f.get(k, 0.0):
            f[k] = W_BODY_META
    return f


class Space:
    """一个空间：vecs[i] 是第 i 篇的 {词: 权重 × idf}；norms[i] 是它的 L2 范数；idf 是 {词: idf}；
    keys[i] 是第 i 篇算点积时用的词（按词排）；index 是倒排索引 {词: [(篇的序号, 值), 序号升序]}。
    只在一篇里出现的词碰不到别的篇，不进 keys 和索引，只算进范数。点积用全部共有的词，不截断
    （截断到每篇几百个词，真实库里四成多的推荐会变）。全库算一遍在真实库上要一分多钟，所以由 core/related_store
    放在子进程里算。"""

    def __init__(self, feats: list[dict[str, float]]):
        self.n = n = len(feats)
        df: Counter = Counter()
        for f in feats:
            df.update(f.keys())
        limit = max(COMMON_MIN, COMMON_RATIO * n)
        self.idf = idf = {k: math.log(1 + n / d) for k, d in df.items() if d <= limit}
        shared = {k for k in idf if df[k] >= 2}
        self.vecs = [{k: w * idf[k] for k, w in f.items() if k in idf} for f in feats]
        self.norms = [math.hypot(*v.values()) for v in self.vecs]
        self.keys: list[list[str]] = []
        self.index: dict[str, list[tuple[int, float]]] = {}
        for i, v in enumerate(self.vecs):
            ks = sorted(v.keys() & shared)   # 按词排：累加顺序和 PYTHONHASHSEED 无关
            self.keys.append(ks)
            for k in ks:
                self.index.setdefault(k, []).append((i, v[k]))

    def cosines(self, a: int) -> dict[int, float]:
        """第 a 篇和每个与它共享至少一个（进了 keys 的）词的篇的余弦，不含 a 自己。"""
        na = self.norms[a]
        if na == 0:
            return {}
        va = self.vecs[a]
        index = self.index
        acc = [0.0] * self.n
        for k in self.keys[a]:
            x = va[k]
            for j, y in index[k]:
                acc[j] += x * y
        acc[a] = 0.0
        norms = self.norms
        return {j: d / (na * norms[j]) for j, d in enumerate(acc) if d}


class Corpus:
    """build 的结果。items 是原样的输入；meta、body 是两个空间；by_path 是 {path: 序号}（同一个 path 取第一篇）。"""

    def __init__(self, items: list[dict]):
        self.items = items
        meta = [features(it) for it in items]
        body = [body_features(it, m) for it, m in zip(items, meta)]
        self.meta = Space(meta)
        self.body = Space(body)
        self.by_path: dict[str, int] = {}
        for i, it in enumerate(items):
            self.by_path.setdefault(it["path"], i)


def build(items: list[dict]) -> Corpus:
    return Corpus(items)


def _is_cjk_key(key: str) -> bool:
    return CJK_FIRST <= ord(key[0]) <= CJK_LAST


def _reason(corpus: Corpus, a: int, b: int) -> str:
    """b 为什么和 a 相关：先是共有的标签（候选自己的写法，按 idf 从高到低、同分按键排），
    再是两边共有的拉丁词（纯数字的、和已列标签重复的不列；两个空间里取贡献大的那个：两篇的值相乘；贡献从大到小、同分按词排）；汉字不列。最多 3 个。"""
    ma, mb = corpus.meta.vecs[a], corpus.meta.vecs[b]
    shown = {tag_key(t): t.strip() for t in reversed(corpus.items[b].get("tags") or [])
             if isinstance(t, str) and t.strip()}   # 同一个键有几种写法时取靠前的
    tags = sorted((k for k in ma if k[0] == "#" and k in mb), key=lambda k: (-corpus.meta.idf[k], k))
    words = [shown[k] for k in tags]
    contrib: dict[str, float] = {}
    for va, vb in ((ma, mb), (corpus.body.vecs[a], corpus.body.vecs[b])):
        for k, x in va.items():
            if k[0] == "#" or _is_cjk_key(k) or k not in vb:
                continue
            if not any(ch.isalpha() for ch in k) or "#" + k in shown:
                continue   # 纯数字（年份）说明不了什么；和已列出的标签同一个词的不再列一遍
            c = x * vb[k]
            if c > contrib.get(k, 0.0):
                contrib[k] = c
    words += sorted(contrib, key=lambda k: (-contrib[k], k))
    words = words[:REASON_MAX]
    return "共同：" + "、".join(words) if words else ""


def _scored(corpus: Corpus, a: int, path: str, min_score: float) -> list[tuple[float, int]]:
    """[(最终分, 序号)]，已排好：分数降序，同分日期新的在前，再同则路径升序。"""
    meta = corpus.meta.cosines(a)
    body = corpus.body.cosines(a)
    items = corpus.items
    scored: list[tuple[float, int]] = []
    for j in meta.keys() | body.keys():
        s = round(meta.get(j, 0.0) + W_BODY_SCORE * body.get(j, 0.0), SCORE_DIGITS)
        if s >= min_score and items[j]["path"] != path:
            scored.append((s, j))
    # 三次稳定排序，从最次要的开始
    scored.sort(key=lambda t: items[t[1]]["path"])
    scored.sort(key=lambda t: items[t[1]].get("date") or "", reverse=True)
    scored.sort(key=lambda t: t[0], reverse=True)
    return scored


def _pick(corpus: Corpus, scored: list[tuple[float, int]], per_group: int, per_source: int,
          total: int) -> list[tuple[float, int]]:
    out: list[tuple[float, int]] = []
    n_group: dict[str, int] = {}
    n_source: dict[str, int] = {}
    for s, j in scored:
        if len(out) >= total:
            break
        it = corpus.items[j]
        group = GROUPS.get(it.get("type"), "")
        source = it.get("source") or ""
        if n_group.get(group, 0) >= per_group or (source and n_source.get(source, 0) >= per_source):
            continue
        n_group[group] = n_group.get(group, 0) + 1
        if source:
            n_source[source] = n_source.get(source, 0) + 1
        out.append((s, j))
    return out


def rank(corpus: Corpus, path: str, *, per_group: int = PER_GROUP, per_source: int = PER_SOURCE,
         total: int = TOTAL, min_score: float = MIN_SCORE) -> list[dict]:
    """和 path 这一篇最相关的几篇。path 不在库里、或这一篇没有可比的词：[]。"""
    a = corpus.by_path.get(path)
    if a is None:
        return []
    out = []
    for s, j in _pick(corpus, _scored(corpus, a, path, min_score), per_group, per_source, total):
        it = corpus.items[j]
        group = GROUPS.get(it.get("type"), "")
        out.append({"path": it["path"], "title": it.get("title") or "", "type": it.get("type") or "",
                    "group": group, "source": it.get("source") or "", "date": it.get("date") or "",
                    "score": s, "reason": _reason(corpus, a, j)})
    return out


def related_map(items: list[dict]) -> dict[str, list[dict]]:
    """全部条目的相关推荐：{path: [{"path", "reason", "score"}]}。同一个 path 出现几次只算第一篇；没有推荐的也在里面（空列表）。"""
    corpus = build(items)
    out: dict[str, list[dict]] = {}
    for path, a in corpus.by_path.items():
        picked = _pick(corpus, _scored(corpus, a, path, MIN_SCORE), PER_GROUP, PER_SOURCE, TOTAL)
        out[path] = [{"path": corpus.items[j]["path"], "reason": _reason(corpus, a, j), "score": s} for s, j in picked]
    return out
