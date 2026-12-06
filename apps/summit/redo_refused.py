"""只重做整理稿里被模型拒绝的段落（redo_speech.py --only-refused 的实现）。

整理稿是怎么来的（pipeline.generate_speech_script）：文字记录按 SPEECH_CHUNK_CHARS["original"]
切成几块，每块单独交给模型整理，输出按顺序拼起来；对照稿再把每个原文段落翻成中文，译文跟在后面
（「> 」引用块）。整理稿里没有记块序号、时间戳这类标记，所以段落和文字记录块的对应关系靠文字对齐：

- 把每块文字记录拆成 6 个词一组，整理稿里每个原文段落用同样方式去对；一个段落和哪一块重合最多，
  它就属于哪一块（至少 2 组重合，而且比第二名多）。模型拒绝时回的话和文字记录对不上，所以拒绝块
  整段对不上任何一块；
- 拒绝块从「认出是拒绝的那一段」开始，到后面第一个能对上文字记录的原文段落之前结束；
  前面最近一个能对上的段落是第 a 块，后面那个是第 c 块，被拒绝的就是 a+1 到 c-1 块；
- 对不上、块序号不连贯、拒绝块大得不合理，都不猜，列进「没法对应」，那一处不动。

只动拒绝块里的段落；整理稿其余部分逐字节不变。
"""
from __future__ import annotations

import collections
import os
import re
import shutil
import time
import unicodedata
from typing import Callable, Optional

from . import pipeline
from core import annotations as core_notes
from core import vault as core_vault

SPEECH_HEADING = "## 演讲稿"
MAX_RETRIES = 2              # 第一次不算，仍被拒绝最多再试 2 次
MAX_BLOCK_PARAS = 60         # 拒绝块超过这个段数多半是对齐出了问题
MAX_BLOCK_SHARE = 0.5        # 拒绝块的字数超过对应文字记录块的一半，也不信
NGRAM = 6
MIN_HITS = 2
SUPPORTED_MODES = ("bilingual", "original")

# ---- 认拒绝的特征（先去掉「> 」「==」「**」和发言人标签，只看开头 200 字）----
# 1. pipeline.looks_like_refusal 已有的英文、中文规则（另外要有下面说明拒绝对象的词，免得「I can't provide that」这种口语被误认）；
# 2. 英文：「I'm not able to / I can't / I cannot / I won't / unable to」+ rewrite/produce/provide/translate/
#    generate/complete/clean up/help with 这类动词，且开头 250 字里有 rewrite/transcript/copyright/
#    as requested/instruction 这类说明是在拒绝这份稿的词（单独一句「I can't provide that」是嘉宾说的话，不算）；
# 3. 中文：「抱歉/对不起/很遗憾，我无法/不能」或「我无法/不能/没法 + 改写/整理/翻译/产出…」，同样要有
#    改写、整理、文字记录、版权、要求、指令这类词；
# 4. 拒绝后面常跟的「我能做的是……」：What I can do instead / Let me know which of these / 我可以提供的帮助 /
#    请告诉我哪一项，以及它下面「- **Summarize** …」「- **概括** …」这样的选项行。
_EN_REFUSE = re.compile(
    r"\b(?:I(?:'|’)?m not able to|I am not able to|I(?:'|’)?m unable to|I am unable to|I can(?:'|’)?t|I cannot|"
    r"I won(?:'|’)?t|I will not|unable to|not able to)\s+(?:\w+\s+){0,2}?"
    r"(?:rewrite|produce|reproduce|provide|translate|generate|complete|clean up|clean|fulfil+|help with|assist with)\b",
    re.I)
_EN_META = re.compile(r"rewrite|transcript|copyright|as requested|as written|instruction|clean(?:ed)?[- ]?up|"
                      r"verbatim|passage|excerpt|this text|the text|this request", re.I)
_ZH_REFUSE_A = re.compile(r"(?:抱歉|对不起|很遗憾|不好意思)[，,、]?\s*我?(?:无法|不能|没法|做不到)")
_ZH_REFUSE_B = re.compile(r"我(?:无法|不能|没法)[^。\n]{0,12}?(?:改写|重写|产出|整理|翻译|生成|提供|完成|复现|处理)")
_ZH_META = re.compile(r"改写|重写|整理|文字记录|转录|版权|指令|要求|这份|这段|这篇")
_FOLLOWUP = re.compile(
    r"^(?:What I can do instead|Let me know which of these|Here(?:'|’)s what I can do|"
    r"我可以提供的帮助|我能做的是|我可以做的是|请告诉我哪一项)|"
    r"^[-*]\s*(?:==)?\s*\*\*(?:Summari[sz]e|Write|Pull|Help|Quote|Provide|Offer|概括|总结|撰写|摘取|帮助|提供)",
    re.I)
_LABEL = re.compile(r"^(?:\*\*[^*\n]+\*\*|\[[^\]\n]+\])\s*[:：]?\s*")


def _plain(paragraph: str) -> str:
    """去掉引用符号、划线、加粗、段首发言人标签，留下可以拿来认的文字。"""
    lines = [re.sub(r"^\s*>\s?", "", ln) for ln in paragraph.strip().splitlines()]
    text = " ".join(lines).replace("==", "")
    text = _LABEL.sub("", text.strip(), count=1)
    return text.replace("**", "").strip()


def refusal_features(paragraph: str) -> list[str]:
    """这一段命中的拒绝特征（名字），没有就是空列表。"""
    text = _plain(paragraph)
    head = text[:200]
    found = []
    if pipeline.looks_like_refusal(head) and (_EN_META.search(text[:250]) or _ZH_META.search(text[:80])):
        found.append("pipeline.looks_like_refusal")
    m = _EN_REFUSE.search(head)
    if m and m.start() < 60 and _EN_META.search(text[:250]):
        found.append("en_cannot_rewrite")
    m = _ZH_REFUSE_A.search(head)
    if m and m.start() < 30 and _ZH_META.search(text[:80]):
        found.append("zh_sorry_cannot")
    m = _ZH_REFUSE_B.search(head)
    if m and m.start() < 30 and _ZH_META.search(text[:80]):
        found.append("zh_cannot_rewrite")
    first_line = re.sub(r"^\s*>\s?", "", paragraph.strip().splitlines()[0]) if paragraph.strip() else ""
    if _FOLLOWUP.search(first_line.strip().lstrip("=").strip()):   # 选项行带着「**」，要在去掉加粗之前看
        found.append("followup_offer")
    return found


def is_refusal_paragraph(paragraph: str) -> bool:
    return bool(refusal_features(paragraph))


# ---- 整理稿正文里的段落和位置 ----
_NOTE_DEF = re.compile(r"^\[\^note-\d+\]:")


def speech_paragraphs(content: str) -> list[tuple[int, int, str]]:
    """「## 演讲稿」下面的段落：[(起, 止, 文字)]，起止是在整份文件里的字符位置（不含前后空白）。
    到下一个二级标题（读后感、以前的划线……）或文末批注脚注为止。"""
    at = content.find(SPEECH_HEADING)
    if at < 0:
        return []
    out: list[tuple[int, int, str]] = []
    cur: Optional[list[int]] = None
    pos = at + len(SPEECH_HEADING)
    for line in content[pos:].splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            if cur is None and (line.startswith("## ") or _NOTE_DEF.match(line)):
                break
            if cur is None:
                cur = [pos + (len(line) - len(line.lstrip())), 0]
            cur[1] = pos + len(line.rstrip())
        elif cur is not None:
            out.append((cur[0], cur[1], content[cur[0]:cur[1]]))
            cur = None
        pos += len(line)
    if cur is not None:
        out.append((cur[0], cur[1], content[cur[0]:cur[1]]))
    return out


# ---- 段落 ↔ 文字记录块 ----
def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


class Anchorer:
    """一个原文段落属于第几块文字记录（从 1 起）；对不上返回 None。"""

    def __init__(self, chunks: list[str]):
        self.index: dict[tuple, set] = collections.defaultdict(set)
        for k, chunk in enumerate(chunks, start=1):
            tk = _tokens(chunk)
            for i in range(len(tk) - NGRAM + 1):
                self.index[tuple(tk[i:i + NGRAM])].add(k)

    def chunk_of(self, paragraph: str) -> Optional[int]:
        tk = _tokens(_LABEL.sub("", paragraph.strip(), count=1))
        hits: collections.Counter = collections.Counter()
        for i in range(len(tk) - NGRAM + 1):
            for k in self.index.get(tuple(tk[i:i + NGRAM]), ()):
                hits[k] += 1
        top = hits.most_common(2)
        if not top or top[0][1] < MIN_HITS:
            return None
        if len(top) > 1 and top[1][1] >= top[0][1]:
            return None
        return top[0][0]


def find_blocks(paras: list[str], chunks: list[str]) -> tuple[list[dict], list[dict]]:
    """返回 (拒绝块, 没法对应的)。块：{first, last（段落序号，从 0 起，含）, chunks（块序号）, features}。
    没法对应：{index, reason}。"""
    anchor = Anchorer(chunks)
    n = len(chunks)
    cache: dict[int, Optional[int]] = {}

    def chunk_of(i: int) -> Optional[int]:
        if i not in cache:
            cache[i] = anchor.chunk_of(paras[i])
        return cache[i]

    def source(i: int) -> bool:   # 原文段落（不是译文引用块）
        return not paras[i].lstrip().startswith(">")

    blocks: list[dict] = []
    problems: list[dict] = []
    floor = -1                    # 上一个块结束的位置
    for s, p in enumerate(paras):
        if s <= floor or not source(s) or not is_refusal_paragraph(p):
            continue
        # 后面第一个对得上的原文段落：拒绝块到它前面一段为止
        end, c = len(paras) - 1, n + 1
        for j in range(s + 1, len(paras)):
            if source(j) and chunk_of(j) is not None:
                end, c = j - 1, chunk_of(j)
                break
        # 前面最近一个对得上的原文段落
        a = 0
        prev = [j for j in range(s - 1, -1, -1) if source(j)]
        if prev:
            found = next((chunk_of(j) for j in prev if chunk_of(j) is not None), None)
            if found is None:
                problems.append({"index": s, "reason": "前面没有能对上文字记录的段落，认不出这一段属于第几块"})
                floor = end
                continue
            a = found
        if c <= a + 1:
            problems.append({"index": s, "reason": f"前面对上第 {a} 块、后面对上第 {c} 块，中间没有被拒绝的块"})
            floor = end
            continue
        ks = list(range(a + 1, c))
        size = sum(len(x) for x in paras[s:end + 1])
        if end - s + 1 > MAX_BLOCK_PARAS or size > MAX_BLOCK_SHARE * sum(len(chunks[k - 1]) for k in ks):
            problems.append({"index": s, "reason": f"拒绝块过大（{end - s + 1} 段、{size} 字），对齐不可信"})
            floor = end
            continue
        feats = sorted({f for j in range(s, end + 1) for f in refusal_features(paras[j])})
        blocks.append({"first": s, "last": end, "chunks": ks, "features": feats})
        floor = end
    return blocks, problems


# ---- 计划和执行 ----
def _marks(text: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in core_notes.MARK_RE.finditer(text)]


def _raw_speech(item: dict) -> str:
    """整理稿的原始文字（保留 \\r\\n）。位置和写回都按它算；scan 另存一份换行统一成 \\n 的 item["speech"]。"""
    return item.get("speech_raw", item["speech"])


def plan(item: dict) -> dict:
    """不调模型：这一篇有哪些拒绝块、块里有哪些划线。"""
    if item["mode"] not in SUPPORTED_MODES:
        raise pipeline.SummarizeError(f"暂只支持原文/对照整理稿（这一篇是 {item['mode']}）")
    content = _raw_speech(item)
    spans = speech_paragraphs(content)
    paras = [t.replace("\r\n", "\n") for _, _, t in spans]
    chunks = pipeline.speech_chunks(item["paragraphs"], item["speakers"], item["speaker_mode"])
    blocks, problems = find_blocks(paras, chunks)
    for b in blocks:
        b["start"], b["end"] = spans[b["first"]][0], spans[b["last"]][1]
        b["paragraphs"] = [paras[j] for j in range(b["first"], b["last"] + 1)]
        b["marks"] = []
        for j in range(b["first"], b["last"] + 1):
            for text, refs in _marks(paras[j]):
                b["marks"].append({"text": text, "refs": refs, "paragraph": j + 1})
    return {"title": item["row"]["entry"]["title"], "paragraphs": len(paras), "chunks": len(chunks),
            "blocks": blocks, "problems": problems}


def check_backup_dir(backup_dir: str, vault_root: str = "") -> str:
    """备份目录不能在笔记库里（库里的文件会被同步、被搜索索引）。返回真实路径。"""
    if not backup_dir:
        raise ValueError("要给 --backup-dir")
    root = os.path.realpath(os.path.expanduser(vault_root or core_vault.vault_root()))
    target = os.path.realpath(os.path.expanduser(backup_dir))
    # 大小写不敏感、NFC/NFD 等价的文件系统（macOS APFS 默认）：两边规整后再比（同 core/paths.same_dir_key）
    root_key = unicodedata.normalize("NFC", root).casefold()
    target_key = unicodedata.normalize("NFC", target).casefold()
    if target_key == root_key or target_key.startswith(root_key + os.sep) or _same_inode_as_ancestor(target, root):
        raise ValueError(f"备份目录不能在笔记库里面：{target}")
    return target


def _same_inode_as_ancestor(target: str, root: str) -> bool:
    """target 自己或它的某一级上级，跟库根是同一个目录（st_dev、st_ino 相同）。
    抓硬链接、另一个挂载点指向库的情况。target 还不存在就从第一个存在的上级开始。"""
    try:
        st = os.stat(root)
    except OSError:
        return False
    root_id = (st.st_dev, st.st_ino)
    cur = target
    while True:
        try:
            cs = os.stat(cur)
            if (cs.st_dev, cs.st_ino) == root_id:
                return True
        except OSError:
            pass   # 这一级还不存在，往上走
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _refused_output(chunk_text: str, out: str) -> Optional[str]:
    """这一块的输出还是不合格就返回原因。"""
    if not out.strip():
        return "输出为空"
    if any(is_refusal_paragraph(p) for p in pipeline._split_speech_paragraphs(out)):
        return "仍是拒绝的话"
    raw = pipeline._raw_chunk_text(chunk_text)
    if raw and re.sub(r"\s+", "", out) == re.sub(r"\s+", "", raw):
        return "模型仍拒绝，只退回了原样文字记录"
    return None


def _replace_marks(old_marks: list[dict], new_block: str) -> tuple[str, list[dict]]:
    """旧划线的字在新块里逐字找得到就重新包上 ==（批注号跟着），找不到的不补，返回在 missed 里。"""
    missed = []
    for mk in old_marks:
        placed = core_notes._place(new_block, mk["text"], mk["refs"], [(0, len(new_block))])
        if placed is None:
            missed.append(mk)
        else:
            new_block = placed
    return new_block, missed


def redo_refused(item: dict, backend: str, model: str, *, backup_dir: str, api_key: str = "",
                 api_base: str = "", vault_root: str = "", dry_run: bool = False,
                 log: Callable = print) -> dict:
    """重做这一篇里被拒绝的块。返回报告：replaced（换掉的块）、still_refused、problems、missed_marks、
    backup（备份文件路径，没写文件就是空）。"""
    p = plan(item)
    report = {"title": p["title"], "blocks": len(p["blocks"]), "replaced": [], "still_refused": [],
              "problems": p["problems"], "missed_marks": [], "lost_refs": [], "backup": "", "dry_run": dry_run,
              "plan": p}
    if dry_run or not p["blocks"]:
        return report
    backup_root = check_backup_dir(backup_dir, vault_root)
    entry, content = item["row"]["entry"], _raw_speech(item)
    chunks = pipeline.speech_chunks(item["paragraphs"], item["speakers"], item["speaker_mode"])
    cache_dir = ""   # 不读缓存：缓存里那次多半就是拒绝
    new_blocks: list[tuple[dict, str]] = []
    for b in p["blocks"]:
        outs, why = [], ""
        for k in b["chunks"]:
            out = ""
            for attempt in range(1 + MAX_RETRIES):
                out = pipeline.regenerate_original_chunk(
                    entry, item["paragraphs"], item["speakers"], item["speaker_mode"], item["lang"], k,
                    backend, api_key, model, api_base, cache_dir=cache_dir)
                why = _refused_output(chunks[k - 1], out) or ""
                if not why:
                    break
                log(f"  第 {k} 块第 {attempt + 1} 次：{why}")
            if why:
                why = f"第 {k} 块重试 {MAX_RETRIES} 次后仍不合格（{why}）"
                break
            outs.append(out)
        new_text = ""
        if not why:
            paras = pipeline._split_speech_paragraphs("\n\n".join(outs))
            try:
                new_text = (pipeline.translate_original_paragraphs(
                    paras, item["lang"], backend, api_key, model, api_base, cache_dir=cache_dir)
                    if item["mode"] == "bilingual" else "\n\n".join(paras))
            except pipeline.SummarizeError as e:
                why = f"翻译没做成（{e}）"
            if not why and any(is_refusal_paragraph(x) for x in pipeline._split_speech_paragraphs(new_text)):
                why = "译文里有拒绝的话"
        if why:
            report["still_refused"].append({"first": b["first"] + 1, "last": b["last"] + 1,
                                            "chunks": b["chunks"], "reason": why})
            continue
        new_text, missed = _replace_marks(b["marks"], new_text)
        report["missed_marks"] += missed
        # 旧块里的批注号：新块里没带上的，脚注留在文末但正文里没人引用了
        kept = set(re.findall(r"\[\^note-\d+\]", new_text))
        old_refs = set(re.findall(r"\[\^note-\d+\]", "\n\n".join(b["paragraphs"])))
        report["lost_refs"] += sorted(old_refs - kept)
        new_blocks.append((b, new_text))
        report["replaced"].append({"first": b["first"] + 1, "last": b["last"] + 1, "chunks": b["chunks"],
                                   "old_paragraphs": len(b["paragraphs"]),
                                   "new_paragraphs": len(pipeline._split_speech_paragraphs(new_text))})
    if not new_blocks:
        return report

    crlf = "\r\n" in content   # CRLF 文件：新块的换行也用 \r\n，跟前后一致
    pieces, pos = [], 0
    for b, new_text in new_blocks:
        if crlf:
            new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
        pieces.append((content[pos:b["start"]], new_text))
        pos = b["end"]
    tail = content[pos:]
    result = "".join(seg + new for seg, new in pieces) + tail

    path = item["speech_path"]
    # 读、写、读回都用 newline=""，\r\n 原样保留。content 来自 scan 的 speech_raw，也是 newline="" 读的
    with open(path, encoding="utf-8", newline="") as f:
        if f.read() != content:   # 调模型要几分钟，期间文件可能被 Obsidian 或服务改过
            raise pipeline.SummarizeError("这篇在重做期间被改过，没有写入，请重跑")
    os.makedirs(backup_root, exist_ok=True)
    backup = os.path.join(backup_root, os.path.basename(path))
    n = 0
    while os.path.exists(backup):
        n += 1
        backup = os.path.join(backup_root, f"{os.path.basename(path)}.{n}")
    shutil.copy2(path, backup)
    report["backup"] = backup
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(result)
    os.replace(tmp, path)
    with open(path, encoding="utf-8", newline="") as f:
        readback = f.read()
    # 读回核对：块外的每一段、段与段之间的空白，逐字节和原文件一致
    ok, at = True, 0
    for seg, new in pieces:
        if not readback.startswith(seg, at):
            ok = False
            break
        at += len(seg)
        if not readback.startswith(new, at):
            ok = False
            break
        at += len(new)
    ok = ok and readback[at:] == tail
    if not ok:
        shutil.copy2(backup, path)
        raise pipeline.SummarizeError("写回后读回核对不一致，已用备份还原")
    for b, _ in new_blocks:
        log(f"✅ {p['title']}：第 {b['first'] + 1}-{b['last'] + 1} 段（文字记录第 {b['chunks']} 块）已重做")
    return report


def format_plan(p: dict) -> str:
    lines = [f"{p['title']}：{p['paragraphs']} 段，文字记录 {p['chunks']} 块，拒绝块 {len(p['blocks'])} 处"]
    for b in p["blocks"]:
        lines.append(f"  第 {b['first'] + 1}-{b['last'] + 1} 段（{len(b['paragraphs'])} 段）→ 文字记录第 {b['chunks']} 块；"
                     f"特征 {', '.join(b['features'])}")
        for j, para in enumerate(b["paragraphs"], start=b["first"] + 1):
            lines.append(f"    [{j}] {para[:60]!r}")
        for mk in b["marks"]:
            lines.append(f"    划线（第 {mk['paragraph']} 段）：{mk['text'][:60]!r}{mk['refs']}")
    for q in p["problems"]:
        lines.append(f"  ⚠️ 第 {q['index'] + 1} 段没法对应，不动：{q['reason']}")
    return "\n".join(lines)
