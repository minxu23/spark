"""手机样例库（apps/mobile-ios/dev/fixture-vault）：按 App 的规则检查结构，防止以后改坏。

书架怎么认（Library.build）、剪藏和随手记的文件名和文件头、对照稿、划线和批注、读后感、公式，
都照手机和电脑的同一套规则查（能用电脑端的纯函数就用，见 core/clip_compose、core/jottings、core/annotations、
apps/reader/server._take_math）。只读仓库里的样例库，不读真实笔记库。"""

import json
import os
import re
import sys
from datetime import date

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from apps.reader import server as reader  # noqa: E402
from core import annotations, clip_compose, clips, doctime, jottings  # noqa: E402

VAULT = os.path.join(ROOT, "apps", "mobile-ios", "dev", "fixture-vault")
TRACK = "Spark/信息跟进/"
CLIPS = "Spark/剪藏"
PAPERS = "Spark/论文"
NOTES = "Spark/笔记"


def tree():
    out = []
    for d, _, files in os.walk(VAULT):
        for f in files:
            out.append(os.path.relpath(os.path.join(d, f), VAULT).replace(os.sep, "/"))
    return sorted(out)


def read(rel):
    return open(os.path.join(VAULT, rel), encoding="utf-8").read()


# ---------------------------------------------------------------- 书架（同 Library.build / Show.load）

def build():
    paths = tree()
    folders = {}
    for p in paths:
        folders.setdefault(os.path.dirname(p), []).append(p)
    shows = []
    for d, files in folders.items():
        is_track = d.startswith(TRACK) and "/" not in d[len(TRACK):]
        is_top = d.startswith("Spark/") and "/" not in d[len("Spark/"):] and d not in ("Spark/信息跟进", CLIPS, PAPERS, NOTES)
        if not (is_track or is_top):
            continue
        name = os.path.basename(d)
        m = json.loads(read(f"{d}/.manifest.json")) if f"{d}/.manifest.json" in paths else {}
        kind = "track" if is_track else ("series" if m.get("content_type") == "series" else "summit")
        eps = []
        for key, row in (m.get("entries") or {}).items():
            if row.get("ok") is not True:
                continue

            def path(k, row=row, d=d):
                v = row.get(k)
                return f"{d}/{v}" if v else None
            rel = path("relative_path")
            eps.append({"id": key, "row": row, "title": row["entry"].get("title", key),
                        "article": rel if kind == "track" else None, "transcript": None if kind == "track" else rel,
                        "speech": path("speech_relative_path"), "note": path("note_relative_path")})
        used = {p for e in eps for p in (e["article"], e["transcript"], e["speech"], e["note"]) if p}
        summary = next((p for p in files if os.path.basename(p) == f"{name}.md"), None)
        docs = sorted(p for p in files if p.endswith(".md") and p not in used and p != summary)
        if eps or docs or summary:
            shows.append({"id": d, "name": name, "kind": kind, "manifest": m, "episodes": eps, "docs": docs, "summary": summary})
    reports = [p for p in paths if p.startswith("output/") and p.endswith(".md") and not p.startswith("output/复盘/")
               and (p.count("/") == 1 or (p.count("/") == 2 and os.path.basename(p).startswith("技术洞察报告_")))]
    reviews = [p for p in paths if p.startswith("output/复盘/") and p.endswith(".md") and p.count("/") == 2]
    clip_files = [p for p in paths if p.startswith(CLIPS + "/") and p.endswith(".md") and p.count("/") == 2
                  and os.path.basename(p) != "索引.md"]
    paper_files = [p for p in paths if clips.is_paper_path(p)]
    note_files = [p for p in paths if p.startswith(NOTES + "/") and p.endswith(".md") and p.count("/") == 2
                  and not os.path.basename(p).startswith(".")]
    return {"shows": shows, "reports": reports, "reviews": reviews, "clips": clip_files, "notes": note_files, "papers": paper_files}


LIB = build()


def shows(kind):
    return [s for s in LIB["shows"] if s["kind"] == kind]


# ---------------------------------------------------------------- 简化版 Markdown 块（同 Markdown.parse 的段落、引用、标题、列表）

def blocks(text):
    if text.startswith("---\n"):
        text = text[text.index("\n---\n", 4) + 5:]
    out, para, quote = [], [], []

    def flush():
        nonlocal para, quote
        if para:
            out.append(("p", "\n".join(para)))
            para = []
        if quote:
            out.append(("q", "\n".join(quote)))
            quote = []
    in_code = False
    for line in text.split("\n"):
        if line.startswith("```"):
            flush()
            in_code = not in_code
            continue
        if in_code:
            continue
        if not line.strip():
            flush()
            continue
        if line.startswith(">"):
            if para:
                flush()
            quote.append(re.sub(r"^> ?", "", line))
            continue
        if quote:
            flush()
        if re.match(r"#{1,6} ", line):
            flush()
            out.append(("h", line))
        elif re.match(r"\s*(?:[-*+]|\d+\.) ", line):
            flush()
            out.append(("li", line))
        else:
            para.append(line)
    flush()
    return out


def has_han(s):
    return re.search(r"[一-鿿]", s) is not None


def is_bilingual(text):
    """同 Markdown.isBilingual：段落（或列表项）后面紧跟一段引用（译文）算一对，至少 3 对并且占段落的三成以上；
    或者每一段外文后面都跟着中文译文（短文章）"""
    b = blocks(text)
    pairs = sum(1 for i in range(len(b) - 1) if b[i + 1][0] == "q" and b[i][0] in ("p", "li")
                or (b[i + 1][0] == "q" and b[i][0] == "q" and has_han(b[i + 1][1]) and not has_han(b[i][1])))
    paras = sum(1 for k, _ in b if k == "p")
    if pairs >= 3 and pairs >= paras * 0.3:
        return True
    mostly_han = lambda s: len(re.findall(r"[一-鿿]", s)) * 5 > len(s)   # noqa: E731
    idx = [i for i, (k, _) in enumerate(b) if k == "p"]
    return bool(idx) and all(i + 1 < len(b) and b[i + 1][0] == "q" and has_han(b[i + 1][1]) and not mostly_han(b[i][1])
                             for i in idx)


# 同手机 Doc.generatedTime（apps/mobile-ios/Spark/Library.swift）：简报的生成时刻，HHmm
GENERATED_TIME_RE = r"(?m)^(?:生成时间：|# 信息简报 · )(?:\d{4}-\d{2}-\d{2}|\d{4}年\d{1,2}月\d{1,2}日) (\d{2}:\d{2})"


def generated_time(text):
    m = re.search(GENERATED_TIME_RE, text[:600])
    return m.group(1).replace(":", "") if m else None


# ---------------------------------------------------------------- 每个页签都有内容

def test_every_shelf_tab_has_content():
    assert len(shows("series")) == 1
    assert len(shows("summit")) == 1
    track = shows("track")
    assert {s["name"] for s in track} == {"Example Lab Blog", "示例科技周刊", "简报"}
    assert len(LIB["clips"]) >= 4
    assert len(LIB["reports"]) == 2 and all(os.path.basename(p).startswith("技术洞察报告_") for p in LIB["reports"])
    assert len(LIB["reviews"]) == 1
    assert len(LIB["notes"]) == 3
    assert len(LIB["papers"]) == 3 and all(s["id"] != PAPERS for s in LIB["shows"])   # 论文有自己的页签，不当节目


def test_manifests_parse_and_point_at_real_files():
    paths = set(tree())
    for s in LIB["shows"]:
        for e in s["episodes"]:
            row = e["row"]
            assert row["entry"]["id"] == e["id"]
            assert re.fullmatch(r"\d{8}", row["entry"].get("publish_date", "")), e["id"]
            assert isinstance(row["summary"]["tldr"], str) and row["summary"]["tldr"]
            for p in (e["article"], e["transcript"], e["speech"], e["note"]):
                assert p is None or p in paths, p


# ---------------------------------------------------------------- 播客：3 期，三种样子

def test_podcast_three_kinds_of_episode():
    show = shows("series")[0]
    assert show["summary"] and "## 节目总结" in read(show["summary"])
    eps = {e["id"]: e for e in show["episodes"]}
    assert len(eps) == 4   # 三种样子各一期，加一期很长的对照整理稿（test_long_documents）
    full = [e for e in eps.values() if e["note"] and e["speech"] and e["transcript"]]
    assert len(full) == 1
    f = full[0]
    assert is_bilingual(read(f["speech"])), "对照整理稿要被认成中英对照"
    assert f["row"].get("speech_lang_mode") == "bilingual"
    note = read(f["note"])
    assert note.startswith("---\n") and "### 本期要点" in note
    # 只有处理记录里的小结：没有小结文件，小结正文在 summary.body
    only_summary = [e for e in eps.values() if not e["note"] and not e["speech"] and not e["row"]["entry"].get("short")]
    assert len(only_summary) == 1 and "### 本期要点" in only_summary[0]["row"]["summary"]["body"]
    # 简讯：只有整理稿
    shorts = [e for e in eps.values() if e["row"]["entry"].get("short") is True]
    assert len(shorts) == 1
    s = shorts[0]
    assert s["speech"] and not s["transcript"] and not s["note"]
    assert s["row"]["entry"]["duration"] <= 180


def test_long_documents():
    """长文：一期 300 段以上原文加译文的对照整理稿（含两行译文、重复的短句），一篇 60 项以上列表（有重复项）的剪藏。
    用来在模拟器里看长文打开、滚动和跨块划线。"""
    show = shows("series")[0]
    long = [e for e in show["episodes"] if e["speech"] and not e["note"] and not e["row"]["entry"].get("short")]
    assert len(long) == 1
    text = read(long[0]["speech"])
    assert is_bilingual(text) and long[0]["row"].get("speech_lang_mode") == "bilingual"
    b = blocks(text)
    pairs = sum(1 for i in range(len(b) - 1) if b[i][0] == "p" and b[i + 1][0] == "q")
    assert pairs >= 300
    assert any(k == "q" and "\n" in t for k, t in b), "要有两行的译文"
    quotes = [t for k, t in b if k == "q"]
    assert len(quotes) - len(set(quotes)) >= 3, "要有重复的译文"
    rel = f"{CLIPS}/20261116_工作台收纳的六十四条小建议.md"
    assert rel in LIB["clips"]
    items = [t for k, t in blocks(read(rel)) if k == "li"]
    assert len(items) >= 60 and len(items) - len(set(items)) >= 8, "列表要够长，并且有重复项"


def test_summit_two_sessions_with_summary():
    summit = shows("summit")[0]
    assert summit["manifest"].get("content_type") == "summit"
    assert summit["summary"] and "## 大会总结" in read(summit["summary"])
    assert len(summit["episodes"]) == 2
    for e in summit["episodes"]:
        assert e["speech"] and e["transcript"]
        assert is_bilingual(read(e["speech"]))
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", e["row"]["entry"]["session_date"])
    ed = summit["manifest"]["event_dates"]
    assert ed["source"] in ("manual", "agenda") and ed["start"] <= ed["end"]


# ---------------------------------------------------------------- 信息

FEED_CLIP = "Spark/信息跟进/Example Lab Blog/20261124_A Window Thermometer Made from Spare Parts.md"


def test_track_two_subscriptions_two_articles_each_and_a_brief():
    """两个订阅各两篇旧写法（「## 小结」「## 原文」）的信息文章；Example Lab Blog 另有一篇剪藏写法的（test_feed_article_in_clip_format）"""
    subs = [s for s in shows("track") if s["episodes"]]
    assert len(subs) == 2
    for s in subs:
        assert len(s["episodes"]) == (3 if s["name"] == "Example Lab Blog" else 2) and not s["docs"]
        langs = set()
        for e in s["episodes"]:
            if e["article"] == FEED_CLIP:
                continue
            text = read(e["article"])
            assert "\n## 小结\n" in text and "\n## 原文\n" in text, e["article"]
            assert re.search(r"^- 来源：", text, re.M) and re.search(r"^- 原文链接：", text, re.M)
            original = text.split("\n## 原文\n", 1)[1]
            letters = len(re.findall(r"[A-Za-z]", original))
            langs.add("en" if letters > len(re.findall(r"[一-鿿]", original)) * 2 else "zh")
            name = os.path.basename(e["article"])
            assert name.startswith(e["row"]["entry"]["publish_date"] + "_")
        assert langs == {"en", "zh"}, s["name"]
    brief = [s for s in shows("track") if s["name"] == "简报"][0]
    assert not brief["episodes"] and len(brief["docs"]) == 1
    text = read(brief["docs"][0])
    assert generated_time(text) == "1805"
    assert generated_time("# 信息简报：x\n\n生成时间：2026-10-30 21:16。本批 3 条") == "2116", "以前的写法也认"
    assert generated_time("# 信息简报 · 2026年10月30日 07:05\n\n正文") == "0705", "没主题的老简报时间在标题里"
    assert generated_time("# 信息简报：x\n\n正文里提到 生成时间：2026年10月30日 21:16") is None, "只认行首"
    swift = open(os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark", "Library.swift"), encoding="utf-8").read()
    assert GENERATED_TIME_RE in swift, "和 Doc.generatedTime 的正则一字不差"
    assert re.match(r"\d{8} 信息简报：", os.path.basename(brief["docs"][0]))


def test_feed_article_in_clip_format():
    """剪藏写法的信息文章（手机上按剪藏排成一页）：文件头、摘要、正文同剪藏；一张图在 attachments/ 里，一张不在、
    只在这个订阅的来源表（.image-sources.json）里（打开时按表下载）。处理记录里存的一句话跟文件头不同：书架以文件头为准"""
    text = read(FEED_CLIP)
    f = clips.frontmatter(text)
    for k in ("title", "source", "url", "published", "clipped", "tldr", "tags"):
        assert f.get(k), k
    assert "\n## 摘要\n" in text and "\n## 正文\n" in text and "\n## 小结\n" not in text
    assert clips.is_feed_article(FEED_CLIP) and clips.article_folder(FEED_CLIP) == "Spark/信息跟进/Example Lab Blog"
    assert is_bilingual(clip_compose.body_of(text)), "正文是对照稿：手机上有语言切换"
    folder = clips.article_folder(FEED_CLIP)
    table = json.loads(read(f"{folder}/.image-sources.json"))
    assert table["version"] == 1
    refs = re.findall(r"^!\[[^\]]*\]\((attachments/[^)]+)\)$", text, re.M)
    assert len(refs) == 2 and sorted(r.split("/", 1)[1] for r in refs) == sorted(table["images"])
    for name, url in table["images"].items():
        assert clips.local_name(url) == f"attachments/{name}", "文件名按地址算（同 clips.local_name）"
        assert clips.image_key_ok_for(folder, f"{folder}/attachments/{name}", url)
    here = [r for r in refs if os.path.exists(os.path.join(VAULT, folder, r))]
    assert len(here) == 1 and open(os.path.join(VAULT, folder, here[0]), "rb").read()[:8] == b"\x89PNG\r\n\x1a\n"
    row = next(e["row"] for s in shows("track") for e in s["episodes"] if e["article"] == FEED_CLIP)
    assert row["entry"]["publish_date"] == "20261124" and row["summary"]["tldr"] != f["tldr"]


# ---------------------------------------------------------------- 剪藏

def clip(rel):
    text = read(rel)
    return text, clips.frontmatter(text)


def test_clips_front_matter_and_file_names():
    for rel in LIB["clips"] + LIB["papers"]:   # 论文的格式和剪藏一样
        text, f = clip(rel)
        stub = annotations.is_stub(text)   # 占位剪藏（正文没抓到）没有一句话摘要和「## 摘要」
        for k in ("title", "source", "url", "clipped") + (() if stub else ("tldr",)):
            assert f.get(k), (rel, k)
        assert ("\n## 摘要\n" in text) != stub and "\n## 正文\n" in text, rel
        assert f"\n[阅读原文]({f['url']})\n" in text, rel
        day = f.get("published") or f["clipped"]
        assert os.path.basename(rel) == clip_compose.file_name(f["title"], date.fromisoformat(day)), rel


def test_long_chinese_clip_has_every_block_kind():
    rel = f"{CLIPS}/20261118_城市夜跑的十年变化.md"
    text, _ = clip(rel)
    assert not is_bilingual(text)
    body = text.split("\n## 正文\n", 1)[1]
    assert re.search(r"^### ", body, re.M) and re.search(r"^#### ", body, re.M)
    assert re.search(r"^- ", body, re.M) and re.search(r"^> ", body, re.M)
    assert re.search(r"^\|---", body, re.M) and "```python" in body
    imgs = re.findall(r"^!\[[^\]]*\]\((attachments/[^)]+)\)\n\n(.+)$", body, re.M)
    assert len(imgs) == 2
    for src, caption in imgs:
        data = open(os.path.join(VAULT, CLIPS, src), "rb").read()
        assert data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) < 50_000
        assert len(caption) <= 50   # 图片下面的短句排成图注（Markdown.captions）


def test_bilingual_clip_is_recognised():
    text, f = clip(f"{CLIPS}/20261105_Notes on Building a Small Weather Station.md")
    assert is_bilingual(text)


def test_clip_with_highlights_notes_and_reflection():
    text, _ = clip(f"{CLIPS}/20261020_慢读一本植物图鉴的方法.md")
    marks = annotations.MARK_TEXT_RE.findall(text)
    assert len(marks) >= 3
    assert any("=" in m for m in marks), "要有一处划线内容里带等号"
    assert "辨认能力 = 观察次数 + 对照次数" in marks
    note = annotations.reading_note(text)
    assert sum(len(i["notes"]) for i in note["items"]) == 2 and not note["loose"]
    assert note["reflection"].startswith("我以前总想")
    # 读后感在「阅读原文」后面、批注脚注前面
    assert text.index("[阅读原文](") < text.index("## 读后感") < text.index("[^note-1]:")
    refs = set(re.findall(r"\[\^note-(\d+)\](?!:)", text))
    assert refs == set(str(k) for k in annotations.note_defs(text))


# ---------------------------------------------------------------- 稍后再读、占位剪藏

LATER_FILES = {
    # 文件 → 加入的时刻（文件头 later:，同电脑 core/annotations.with_later 的写法）
    f"{CLIPS}/20261118_城市夜跑的十年变化.md": "2026-11-23T08:15:20+00:00",                                 # 剪藏，有文件头
    "Spark/Quiet Workshop/notes/20261119 Episode 12 Keeping a Lab Notebook.md": "2026-11-22T21:40:05+00:00",   # 一期节目记在小结上
    "Spark/信息跟进/示例科技周刊/20261028_本地图书馆开始出借测量工具.md": "2026-11-21T09:02:11+00:00",     # 信息文章，原来没有文件头
    f"{CLIPS}/20261123_example.com weekly lab-notes-draft.md": "2026-11-23T18:30:00+00:00",                 # 占位剪藏
}


def test_later_files_and_order():
    """三类文章加了稍后再读，再加一篇占位剪藏；别的文件都不在稍后再读里。书架「稍后再读」按加入时刻从新到旧。"""
    found = {}
    for rel in tree():
        if rel.endswith(".md"):
            t = read(rel)
            if annotations.is_later(t):
                found[rel] = annotations.later_value(t)
    assert found == LATER_FILES
    for rel, at in found.items():
        assert annotations.annotatable(rel), rel
        assert annotations.later_at(read(rel)) is not None and annotations.later_at(read(rel)).isoformat() == at, rel
        assert annotations.with_later(annotations.with_later(read(rel), False), True, at) == read(rel), "移出再加回去，文件一字不变"
    newest_first = sorted(found, key=lambda r: annotations.later_at(read(r)), reverse=True)
    assert newest_first[0].endswith("lab-notes-draft.md") and newest_first[-1].endswith("本地图书馆开始出借测量工具.md")


def test_stub_clip_matches_desktop_render():
    stubs = [rel for rel in LIB["clips"] if annotations.is_stub(read(rel))]
    assert len(stubs) == 1
    text = read(stubs[0])
    url = clips.frontmatter(text)["url"]
    at = doctime.parse(clips.frontmatter(text)["clipped_at"])
    want = annotations.with_later(clip_compose.render_stub(url, "", "朋友推荐的，周末再读", at), True, doctime.iso(at))
    assert text == want, "占位剪藏要和电脑 clip_compose.render_stub 写出来的一字不差"
    assert f"## 正文\n\n{clip_compose.STUB_NOTE}\n\n[阅读原文]({url})" in text


def test_clip_with_long_title():
    long = [rel for rel in LIB["clips"] if len(clip(rel)[1]["title"]) > 60]
    assert len(long) == 1
    title = clip(long[0])[1]["title"]
    assert os.path.basename(long[0]) == f"20261002_{title[:60]}.md"   # 文件名按码位截到 60


def test_math_article():
    found = []
    for rel in LIB["clips"]:
        _, maths = reader._take_math(read(rel))
        if maths:
            found.append((rel, maths))
    assert len(found) == 1
    _, maths = found[0]
    assert any(display for display, _ in maths) and any(not display for display, _ in maths)


def test_clip_index_lists_every_clip():
    index = read(f"{CLIPS}/索引.md")
    assert index.startswith("# 剪藏索引\n")
    for rel in LIB["clips"]:
        assert f"](<{os.path.basename(rel)}>)" in index, rel
    assert f"共 {len(LIB['clips'])} 篇" in index


def test_paper_index_and_samples():
    """论文：索引由 core/clips.rebuild_index 生成（逐字一样），一篇带 attachments 图片，一篇带划线和批注。"""
    index = read(f"{PAPERS}/索引.md")
    assert index == clips.render_index(clips.load_clips(VAULT, clips.PAPERS_DIR), clips.PAPERS_DIR)
    assert index.startswith("# 论文索引\n") and f"共 {len(LIB['papers'])} 篇" in index
    with_image = [rel for rel in LIB["papers"] if re.search(r"^!\[[^\]]*\]\(attachments/[^)]+\)$", read(rel), re.M)]
    assert len(with_image) == 1
    src = re.search(r"^!\[[^\]]*\]\((attachments/[^)]+)\)$", read(with_image[0]), re.M).group(1)
    assert open(os.path.join(VAULT, PAPERS, src), "rb").read()[:8] == b"\x89PNG\r\n\x1a\n"
    marked = [rel for rel in LIB["papers"] if annotations.MARK_TEXT_RE.findall(read(rel))]
    assert len(marked) == 1
    note = annotations.reading_note(read(marked[0]))
    assert sum(len(i["notes"]) for i in note["items"]) == 2 and not note["loose"]
    # 剪藏索引里没有论文
    assert not any(os.path.basename(rel) in read(f"{CLIPS}/索引.md") for rel in LIB["papers"])


# ---------------------------------------------------------------- 随手记

def test_jottings_two_months():
    months = set()
    for rel in LIB["notes"]:
        text = read(rel)
        info = jottings.parse(text, os.path.basename(rel))
        assert clips.frontmatter(text).get("title") == info["title"]
        assert re.search(r"^- 收录时间：\d{4}年\d{2}月\d{2}日，\d{2}:\d{2}（UTC[+-]\d+）$", text, re.M), rel
        # 新建那天按文件头里写着的时刻自己的时差算（jottings.file_name 按本机时区，换了时区的机器上会差一天）
        assert os.path.basename(rel) == clip_compose.file_name(info["title"], info["created"].date()), rel
        months.add(info["created"].strftime("%Y-%m"))
    assert len(months) == 2


# ---------------------------------------------------------------- 报告、复盘

def test_reports_and_review():
    for rel in LIB["reports"]:
        assert re.fullmatch(r"output/技术洞察报告_.+_\d{8}\.md", rel)
        assert read(rel).startswith("# ")
    review = LIB["reviews"][0]
    assert re.fullmatch(r"output/复盘/复盘_阅读_.+_\d{8}-\d{8}\.md", review)
    assert re.match(r"# .+\n", read(review))   # 复盘的标题写在第一行


# ---------------------------------------------------------------- 全部内容

def all_dates():
    out = []
    for s in LIB["shows"]:
        out += [e["row"]["entry"]["publish_date"] for e in s["episodes"]]
    for rel in LIB["clips"] + LIB["papers"]:
        f = clip(rel)[1]
        out += [f["clipped"].replace("-", "")] + ([f["published"].replace("-", "")] if f.get("published") else [])
    for rel in LIB["notes"] + LIB["reports"] + LIB["reviews"] + [d for s in LIB["shows"] for d in s["docs"]]:
        out += re.findall(r"(?<!\d)(20\d{6})(?!\d)", os.path.basename(rel))
    return sorted(date(int(d[:4]), int(d[4:6]), int(d[6:])) for d in out)


def test_dates_span_about_two_months():
    ds = all_dates()
    assert (ds[-1] - ds[0]).days <= 62
    assert len({(d.year, d.month) for d in ds}) >= 2


@pytest.mark.parametrize("rel", [p for p in tree() if p.endswith((".md", ".json"))])
def test_no_real_links_and_wording(rel):
    text = read(rel)
    for host in re.findall(r"https?://([^/\s)\"'>]+)", text):
        assert host in ("example.com", "example.org"), (rel, host)
    assert "标注" not in text, rel   # 「笔记」里分划线、批注、读后感，不用「标注」


def test_not_in_app_bundle():
    """样例库不在 Xcode 同步进 App 的文件夹里（Spark/、Shared/、SparkShare/）"""
    pbx = open(os.path.join(ROOT, "apps", "mobile-ios", "Spark.xcodeproj", "project.pbxproj"), encoding="utf-8").read()
    synced = set(re.findall(r"isa = PBXFileSystemSynchronizedRootGroup;\s*path = (\w+);", pbx))
    assert synced == {"Spark", "Shared", "SparkShare"}
