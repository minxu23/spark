"""/read：在网页里读 Spark 产物。"""

import json
import re
import os
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark
from apps.read import server as reader
from core import clips


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    show = tmp_path / "Spark" / "Show"
    for d in ("notes", "speech", "transcripts", ".cache"):
        (show / d).mkdir(parents=True)
    (show / "Show.md").write_text("# Show\n\n> 共 1 期\n\n- [第一期](<notes/20260110 第一期.md>)\n", encoding="utf-8")
    (show / "notes" / "20260110 第一期.md").write_text(
        '---\n节目: "[[Show]]"\n话题: ["A", "B"]\n链接: "https://example.com/v"\n---\n\n'
        "# 第一期\n\n> 一句话\n\n- [整理稿](<../speech/20260110_第一期.md>)\n\n<script>alert(1)</script>\n",
        encoding="utf-8")
    (show / "speech" / "20260110_第一期.md").write_text(
        "# 第一期\n\n## 演讲稿\n\nHello world.\n\n> 你好，世界。\n\nSecond.\n\n> 第二段。\n", encoding="utf-8")
    # 小结和整理稿登记成同一期（core/catalog 第 3 条：没登记的是未归档，各算各的）
    (show / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {
        "e1": {"rank": 1, "ok": True, "entry": {"id": "e1", "title": "第一期", "publish_date": "20260110"},
               "note_relative_path": "notes/20260110 第一期.md", "speech_relative_path": "speech/20260110_第一期.md"}}},
        ensure_ascii=False), encoding="utf-8")
    (show / ".cache" / "x.md").write_text("secret", encoding="utf-8")
    return tmp_path


def _get(c, path):
    return c.get(urllib.parse.quote(path, safe="/?=&"))


def _client():
    from werkzeug.test import Client
    return Client(spark.application)


def test_首页列出节目_文件夹页排出主页(vault):
    c = _client()
    r = _get(c, "/read/")
    assert r.status_code == 200 and "Show" in r.get_data(as_text=True)
    assert _get(c, "/read/f/Show").status_code in (301, 302, 308), "文件夹不带斜杠要跳转，相对链接才解析得对"
    page = _get(c, "/read/f/Show/").get_data(as_text=True)
    assert "共 1 期" in page and "第一期" in page


def test_笔记_frontmatter_维基链接_外链_转义(vault):
    page = _get(_client(), "/read/f/Show/notes/20260110 第一期.md").get_data(as_text=True)
    assert '<dl class="meta">' in page
    assert 'href="/read/f/Show/"' in page, "[[Show]] 指向节目文件夹页"
    assert '<span class="chip">A</span>' in page
    assert 'target="_blank"' in page
    assert "<script>alert" not in page, "正文里的原始 HTML 要转义"


def test_顶栏回首页_手机上面包屑只留上一级(vault):
    c = _client()
    ep = _get(c, "/read/f/Show/notes/20260110 第一期.md").get_data(as_text=True)
    assert '<a class="home" href="/"' in ep
    assert '<a href="/read/f/Show/" class="up">Show</a>' in ep, "单集回到节目，不回到 notes 文件夹"
    assert ep.count('class="up"') == 1
    folder = _get(c, "/read/f/Show/notes/").get_data(as_text=True)
    assert '<a href="/read/f/Show/" class="up">Show</a>' in folder
    home = _get(c, "/read/").get_data(as_text=True)
    assert '<span class="up">书架</span>' in home, "首页没有上级，留当前这一项"


def test_整理稿排成原文译文对照(vault):
    page = _get(_client(), "/read/f/Show/speech/20260110_第一期.md").get_data(as_text=True)
    assert page.count('class="pair"') == 2
    assert '<main class="wide">' in page


def test_笔记里的引用块不当成译文(vault):
    page = _get(_client(), "/read/f/Show/notes/20260110 第一期.md").get_data(as_text=True)
    assert 'class="pair"' not in page


@pytest.mark.parametrize("path", [
    "/read/f/Show/.manifest.json", "/read/f/Show/.cache/x.md", "/read/f/../../etc/passwd",
])
def test_隐藏文件_越界路径都是_404(vault, path):
    assert _get(_client(), path).status_code == 404


def test_每页都有阅读设置面板_偏好在首屏前套上(vault):
    page = _get(_client(), "/read/f/Show/notes/20260110 第一期.md").get_data(as_text=True)
    head = page.split("</head>")[0]
    assert "/read/static/theme.js" in head, "theme.js 要在 head 里同步加载，否则会先闪一下默认配色"
    assert 'id="aa"' in page and 'id="prefs"' in page
    for theme in ("auto", "kami", "white", "sepia", "gray", "night"):
        assert f'data-theme="{theme}"' in page
    assert _get(_client(), "/read/static/theme.js").status_code == 200


def test_阅读偏好和设置页共用一份脚本_配色字体CSS(vault):
    c = _client()
    r = _get(c, "/read/f/Show/notes/20260110 第一期.md")
    page = r.get_data(as_text=True)
    head = page.split("</head>")[0]
    assert '<html lang="zh-CN" class="reader">' in page, "配色 token 只挂在阅读页的 <html class=reader> 上"
    # 共用脚本定义 SparkRead，theme.js 用它首屏前套上偏好，所以顺序不能反
    assert head.index("/static/common/read-prefs.js") < head.index("/read/static/theme.js")
    assert head.index("/static/common/read-prefs.css") < head.index("/read/static/reader.css")
    assert 'href="/settings#reading"' in page, "「Aa」里有去设置页选更多字体的入口"
    # 只有三个常用字体按钮，更多字体在设置页
    assert page.count('class="opt " data-font=') == 3
    # CSP 没放松：普通页面仍然不许内联脚本
    csp = r.headers["Content-Security-Policy"]
    assert "script-src 'self';" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    for path in ("/static/common/read-prefs.js", "/static/common/read-prefs.css"):
        assert _get(c, path).status_code == 200, path


def test_字体选项在CSS里都有字体栈_都以通用字体收尾():
    import re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "static", "common", "read-prefs.js"), encoding="utf-8") as f:
        js = f.read()
    with open(os.path.join(root, "static", "common", "read-prefs.css"), encoding="utf-8") as f:
        css = f.read()
    keys = re.findall(r"\{ key: '([\w-]+)'", js)
    assert len(keys) >= 15 and keys[:3] == ["serif", "sans", "kai"]
    for k in keys + ["custom"]:
        m = re.search(r'\[data-font="%s"\] \{ --body-font: ([^}]+); \}' % re.escape(k), css)
        assert m, f"字体 {k} 在 read-prefs.css 里没有字体栈"
        stack = m.group(1)
        assert stack.endswith(("serif", "sans-serif", "monospace", "var(--serif)", "var(--sans)", "var(--kai)")), k
    for theme in ("kami", "white", "sepia", "gray", "night"):
        assert f'.read-scope[data-theme="{theme}"]' in css and f'html.reader[data-theme="{theme}"]' in css
    assert '.read-scope[data-theme="auto"]' in css



# ---------------------------------------------------------------- 高亮 / 摘录

NOTE = "Show/notes/20260110 第一期.md"


def _note_path(vault):
    return vault / "Spark" / "Show" / "notes" / "20260110 第一期.md"


def _write_note(vault, body):
    p = _note_path(vault)
    p.write_text('---\n节目: "[[Show]]"\n---\n\n# 第一期\n\n' + body, encoding="utf-8")
    return str(os.stat(p).st_mtime_ns)


def _post(c, url, **body):
    return c.post(url, json=body)


def test_高亮写回原文_页面渲染成_mark(vault):
    mtime = _write_note(vault, "Sacks 搬到了奥斯汀，**财富税**导致富人出走。\n")
    c = _client()
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="搬到了奥斯汀", before="Sacks ")
    assert r.status_code == 200, r.get_json()
    assert "==搬到了奥斯汀==" in _note_path(vault).read_text(encoding="utf-8")
    assert "<mark>搬到了奥斯汀</mark>" in r.get_json()["html"]
    # 跨加粗也能对上，整段连格式一起包住
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=r.get_json()["mtime"], text="财富税导致", before="")
    assert r.status_code == 200, r.get_json()
    assert "==**财富税**导致==" in _note_path(vault).read_text(encoding="utf-8")


def test_同样的话出现两次_按前文挑(vault):
    mtime = _write_note(vault, "甲说：看好。\n\n乙说：看好。\n")
    r = _post(_client(), "/read/api/highlight", path=NOTE, mtime=mtime, text="看好", before="乙说：")
    assert r.status_code == 200
    assert "乙说：==看好==" in _note_path(vault).read_text(encoding="utf-8")
    assert "甲说：看好" in _note_path(vault).read_text(encoding="utf-8")


def test_高亮对不上或跨段落时拒绝_文件不动(vault):
    mtime = _write_note(vault, "第一段。\n\n第二段 [链接](https://x.com) 后面。\n")
    before = _note_path(vault).read_text(encoding="utf-8")
    c = _client()
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="第一段。\n\n第二段")
    assert r.status_code == 400 and "跨了段落" in r.get_json()["error"]
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="链接 后面")
    assert r.status_code == 400
    assert _note_path(vault).read_text(encoding="utf-8") == before


def test_文件在别处改过_拒绝写(vault):
    _write_note(vault, "内容。\n")
    r = _post(_client(), "/read/api/highlight", path=NOTE, mtime="1", text="内容")
    assert r.status_code == 409 and "改过了" in r.get_json()["error"]


def test_取消高亮(vault):
    mtime = _write_note(vault, "一 ==重点== 二 ==重点== 三\n")
    r = _post(_client(), "/read/api/highlight", path=NOTE, mtime=mtime, text="重点", nth=1, remove=True)
    assert r.status_code == 200, r.get_json()
    assert "一 ==重点== 二 重点 三" in _note_path(vault).read_text(encoding="utf-8")


def test_摘录存进摘录本_新的在上面_同时高亮(vault):
    mtime = _write_note(vault, "第一句话。第二句话。\n")
    c = _client()
    r = _post(c, "/read/api/excerpt", path=NOTE, mtime=mtime, text="第一句话", thought="值得记")
    assert r.status_code == 200, r.get_json()
    r = _post(c, "/read/api/excerpt", path=NOTE, mtime=r.get_json()["mtime"], text="第二句话")
    assert r.status_code == 200, r.get_json()
    book = (vault / "Spark" / "摘录.md").read_text(encoding="utf-8")
    assert book.startswith("# 摘录")
    assert book.index("> 第二句话") < book.index("> 第一句话"), "新的在上面"
    assert "想法：值得记" in book
    assert "[[Spark/Show/notes/20260110 第一期|Show · 第一期]]" in book
    assert "==第一句话==。==第二句话==" in _note_path(vault).read_text(encoding="utf-8")
    # 摘录本里的出处链接在阅读页能点回原文；摘录本自己不能再摘录
    page = _get(c, "/read/f/摘录.md").get_data(as_text=True)
    assert 'href="/read/f/Show/notes/20260110%20%E7%AC%AC%E4%B8%80%E6%9C%9F.md"' in page
    assert 'data-excerptable="false"' in page


def test_摘录对不上原文时照样存_只是不高亮(vault):
    mtime = _write_note(vault, "看 [这里](https://x.com) 的说明。\n")
    r = _post(_client(), "/read/api/excerpt", path=NOTE, mtime=mtime, text="这里 的说明")
    d = r.get_json()
    assert r.status_code == 200 and "没加高亮" in d["note"]
    assert "> 这里 的说明" in (vault / "Spark" / "摘录.md").read_text(encoding="utf-8")


def test_标注接口不碰隐藏文件和库外路径(vault):
    c = _client()
    for p in (".cache/x.md", "../../etc/passwd", "Show/.manifest.json"):
        assert _post(c, "/read/api/highlight", path=p, text="x").status_code == 400


def _seed_episode(vault):
    """一期完整的：笔记 + 整理稿 + 文字记录，manifest 里对得上。"""
    show = vault / "Spark" / "Show"
    (show / ".manifest.json").write_text(json.dumps({"entries": {"e1": {
        "ok": True, "note_relative_path": "notes/20260110 第一期.md",
        "speech_relative_path": "speech/20260110_第一期.md",
        "relative_path": "transcripts/20260110_第一期.md"}}}), encoding="utf-8")
    (show / "transcripts" / "20260110_第一期.md").write_text("# 第一期\n\n完整的文字记录在这里。\n", encoding="utf-8")
    _write_note(vault, "本期要点。\n")
    return show


def _mt(p):
    return str(os.stat(p).st_mtime_ns)


def test_整理稿里的高亮汇总到这期笔记_取消时一起删(vault):
    show = _seed_episode(vault)
    speech = show / "speech" / "20260110_第一期.md"
    c = _client()
    r = _post(c, "/read/api/highlight", path="Show/speech/20260110_第一期.md", mtime=_mt(speech), text="Hello world")
    assert r.status_code == 200, r.get_json()
    note = _note_path(vault).read_text(encoding="utf-8")
    assert note.endswith("## 我的高亮\n\n- Hello world（[整理稿](<../speech/20260110_第一期.md>)）\n")
    tr = show / "transcripts" / "20260110_第一期.md"
    r = _post(c, "/read/api/highlight", path="Show/transcripts/20260110_第一期.md", mtime=_mt(tr), text="文字记录")
    assert r.status_code == 200, r.get_json()
    assert "- 文字记录（[文字记录](<../transcripts/20260110_第一期.md>)）" in _note_path(vault).read_text(encoding="utf-8")
    # 取消整理稿那条：只删它；两条都取消后标题也去掉
    r = _post(c, "/read/api/highlight", path="Show/speech/20260110_第一期.md", mtime=_mt(speech),
              text="Hello world", remove=True)
    assert r.status_code == 200, r.get_json()
    note = _note_path(vault).read_text(encoding="utf-8")
    assert "Hello world" not in note and "- 文字记录" in note
    r = _post(c, "/read/api/highlight", path="Show/transcripts/20260110_第一期.md", mtime=_mt(tr),
              text="文字记录", remove=True)
    assert r.status_code == 200
    note = _note_path(vault).read_text(encoding="utf-8")
    assert "我的高亮" not in note and note.endswith("本期要点。\n")


def test_小结自己的划线不再另记汇总_汇总里不能再高亮(vault):
    _seed_episode(vault)
    c = _client()
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=_mt(_note_path(vault)), text="本期要点")
    assert r.status_code == 200, r.get_json()
    note = _note_path(vault).read_text(encoding="utf-8")
    # 重新生成小结时 carry_over 原处接回去，不用在「我的高亮」再记一份
    assert "==本期要点==。" in note and "我的高亮" not in note
    p = _note_path(vault)
    p.write_text(note + "\n## 我的高亮\n\n- 别处的一句\n", encoding="utf-8")
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=_mt(p), text="别处的一句", in_summary=True)
    assert r.status_code == 400 and "高亮汇总" in r.get_json()["error"]


def test_不是某一期的文件只在原文高亮(vault):
    _seed_episode(vault)
    home = vault / "Spark" / "Show" / "Show.md"
    r = _post(_client(), "/read/api/highlight", path="Show/Show.md", mtime=_mt(home), text="共 1 期")
    assert r.status_code == 200, r.get_json()
    assert "我的高亮" not in _note_path(vault).read_text(encoding="utf-8")


# ---------------------------------------------------------------- 笔记洞察的报告和演示

DECK_HTML = ('<!doctype html><html><head><title>d</title></head><body>'
             '<div id="top"><span id="pageNo">1 / 3</span></div><div id="stage"><div class="slide" id="slide"></div></div>'
             '<script type="application/json" id="deckdata">{}</script><script>/* deck */</script></body></html>')


def _seed_report(vault):
    out = vault / "output"
    out.mkdir()
    (out / "报告A.md").write_text("# 报告A\n\n## 执行摘要\n\n推理成本一年降了十倍。\n", encoding="utf-8")
    (out / "报告A.deck.html").write_text(DECK_HTML, encoding="utf-8")
    (out / "孤儿.deck.html").write_text(DECK_HTML, encoding="utf-8")
    return out


def test_报告目录出现在首页和列表里_带演示入口(vault):
    _seed_report(vault)
    c = _client()
    assert "笔记洞察报告" in _get(c, "/read/").get_data(as_text=True)
    page = _get(c, "/read/r/").get_data(as_text=True)
    assert 'href="/read/r/%E6%8A%A5%E5%91%8AA.md"' in page
    assert 'class="aside" href="/read/r/%E6%8A%A5%E5%91%8AA.deck.html">演示' in page
    page = _get(c, "/read/r/报告A.md").get_data(as_text=True)
    assert "推理成本一年降了十倍" in page and 'aria-label="看演示"' in page
    assert 'data-path="@r/报告A.md"' in page


def test_报告里的高亮汇总在报告自己末尾(vault):
    out = _seed_report(vault)
    rep = out / "报告A.md"
    r = _post(_client(), "/read/api/highlight", path="@r/报告A.md", mtime=_mt(rep), text="降了十倍")
    assert r.status_code == 200, r.get_json()
    text = rep.read_text(encoding="utf-8")
    assert "一年==降了十倍==。" in text and text.endswith("## 我的高亮\n\n- 降了十倍\n")


def test_演示页注入标注脚本_只有这里放开内联脚本(vault):
    _seed_report(vault)
    c = _client()
    r = _get(c, "/read/r/报告A.deck.html")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "/read/static/deck-annotate.js" in page
    assert page.index("deck-annotate.js") < page.index("</body>")
    assert "'unsafe-inline'" in r.headers["Content-Security-Policy"].split("script-src")[1].split(";")[0]
    r = _get(c, "/read/r/报告A.md")
    assert "'unsafe-inline'" not in r.headers["Content-Security-Policy"].split("script-src")[1].split(";")[0]
    assert _get(c, "/read/r/孤儿.deck.html").status_code == 404, "没有同名报告的演示没地方存高亮"


def test_演示上的高亮记进报告_读回来_能取消(vault):
    out = _seed_report(vault)
    c = _client()
    r = _post(c, "/read/api/deck_highlight", deck="@r/报告A.deck.html", slide=3, text="推理  成本\n下降")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["items"] == [{"slide": 3, "text": "推理 成本 下降"}]
    rep = (out / "报告A.md").read_text(encoding="utf-8")
    assert "- 推理 成本 下降（[演示第 3 页](<报告A.deck.html#3>)）" in rep
    items = _get(c, "/read/api/deck_highlights?deck=@r/报告A.deck.html").get_json()["items"]
    assert items == [{"slide": 3, "text": "推理 成本 下降"}]
    # 报告页里取消同样文字的普通高亮，不会误删演示那条
    r = _post(c, "/read/api/deck_highlight", deck="@r/报告A.deck.html", slide=3, text="推理 成本 下降", remove=True)
    assert r.status_code == 200 and r.get_json()["items"] == []
    assert "我的高亮" not in (out / "报告A.md").read_text(encoding="utf-8")


def test_open_按绝对路径跳到阅读页(vault):
    out = _seed_report(vault)
    c = _client()
    r = c.get("/read/open", query_string={"path": str(out / "报告A.deck.html")})
    assert r.status_code in (301, 302) and r.headers["Location"].endswith("/read/r/%E6%8A%A5%E5%91%8AA.deck.html")
    r = c.get("/read/open", query_string={"path": str(_note_path(vault))})
    assert r.status_code in (301, 302) and "/read/f/Show/notes/" in r.headers["Location"]
    for bad in ("/etc/passwd", str(vault / "Spark" / "Show" / ".manifest.json")):
        assert c.get("/read/open", query_string={"path": bad}).status_code == 404


# ---------------------------------------------------------------- 层级和导航：元信息折叠、锚点、目录、单集列表

def test_标题锚点唯一_重名和特殊字符_每次一样():
    md = ("# 标题\n\n## 背景\n\n一。\n\n## 背景\n\n二。\n\n## A & B：“引号”？\n\n## prefs\n\n### 🗣️ \n\n"
          "## Why it *matters*\n\n> ## 为什么重要\n")
    _t, out = reader.render_markdown(md, "/nonexistent")
    ids = __import__("re").findall(r'<h[1-6] id="([^"]*)"', out)
    assert ids == ["标题", "背景", "背景-2", "a-b引号", "prefs-2", "section", "why-it-matters"]
    assert len(ids) == len(set(ids)), "锚点不能重复；和页面上 #prefs 这类已有的 id 也不能撞"
    assert "<h2>为什么重要</h2>" in out, "引用块里的标题（译文）不加锚点"
    assert reader.render_markdown(md, "/nonexistent")[1] == out, "同一篇每次渲染锚点一样"


def _note_with_sections(vault, n):
    body = "开头一段。\n\n" + "".join(f"## 第{i}节\n\n第{i}节的内容。\n\n" for i in range(1, n + 1))
    return _write_note(vault, body)


def test_标题够多才出目录_点目录就是锚点跳转(vault):
    _note_with_sections(vault, 2)
    page = _get(_client(), "/read/f/" + NOTE).get_data(as_text=True)
    assert "toc-side" not in page and "toc-top" not in page
    _note_with_sections(vault, 3)
    page = _get(_client(), "/read/f/" + NOTE).get_data(as_text=True)
    assert '<main class="has-toc">' in page
    assert page.count('href="#第2节"') == 2, "宽屏侧栏和窄屏折叠目录各一份"
    assert '<h2 id="第2节">第2节</h2>' in page
    assert '<details class="toc-top">' in page and '<nav class="toc-side"' in page


def test_文字记录里反复出现的发言人标题不进目录(vault):
    tr = vault / "Spark" / "Show" / "transcripts" / "20260110_第一期.md"
    tr.write_text("# 第一期\n\n## 文字记录\n\n" + "### 🗣️ 甲\n\n话。\n\n### 🗣️ 乙\n\n话。\n\n" * 5, encoding="utf-8")
    page = _get(_client(), "/read/f/Show/transcripts/20260110_第一期.md").get_data(as_text=True)
    assert "toc-side" not in page
    assert 'id="甲-5"' in page, "发言人标题照样有锚点"


def test_元信息默认折起_只露一行_内容还在(vault):
    speech = vault / "Spark" / "Show" / "speech" / "20260110_第一期.md"
    speech.write_text("# 第一期\n\n- 所属节目：Show\n- 链接：https://example.com/v\n- 时长：约 1:00:00\n"
                      "- 说明：本文由 AI 整理\n\n## 演讲稿\n\nHello world.\n\n> 你好，世界。\n", encoding="utf-8")
    page = _get(_client(), "/read/f/Show/speech/20260110_第一期.md").get_data(as_text=True)
    assert '<details class="docmeta"><summary>Show · 2026-01-10 · 约 1:00:00</summary>' in page
    assert "<li>说明：本文由 AI 整理</li>" in page, "元信息只是折起来，没删"
    assert '<details class="docmeta" open' not in page
    assert page.index("<h1") < page.index("docmeta") < page.index("演讲稿"), "标题在前，元信息紧跟其后"
    # 笔记：frontmatter 折进去，放在标题和一句话摘要后面
    page = _get(_client(), "/read/f/" + NOTE).get_data(as_text=True)
    assert '<details class="docmeta"><summary>Show · 2026-01-10</summary><dl class="meta">' in page
    assert page.index("一句话") < page.index("docmeta")


def test_正文里普通的键值列表不当元信息(vault):
    _write_note(vault, "## 要点\n\n- 背景：一\n- 方法：二\n")
    page = _get(_client(), "/read/f/" + NOTE).get_data(as_text=True)
    assert "<li>背景：一</li>" in page and 'class="meta-list"' not in page


def test_节目文件夹_单集列表在前_可读标题日期类型_不重复主页(vault):
    _seed_episode(vault)
    c = _client()
    page = _get(c, "/read/f/Show/").get_data(as_text=True)
    eps = page[page.index('id="episodes"'):page.index("</section>")]
    assert '<span class="date">2026-01-10</span><span class="name">第一期</span>' in eps
    for kind in ("笔记", "整理稿", "文字记录"):
        assert f">{kind}</a>" in eps
    assert eps.count('<li class="ep">') == 1, "同一期的三种文件并成一行"
    assert page.index('id="episodes"') < page.index("共 1 期"), "单集列表排在主页内容前面"
    files = page[page.index('class="files"'):]
    assert "Show.md" not in files and ">Show<" not in files, "主页已经排在页面上，文件列表里不再出现"
    assert "笔记 · notes/" in files
    # 子文件夹：显示可读标题、日期、类型，不是文件名
    (vault / "Spark" / "Show" / "notes" / "20260201 raw_file_name.md").write_text(
        "# 可读的标题\n\n内容\n", encoding="utf-8")
    page = _get(c, "/read/f/Show/notes/").get_data(as_text=True)
    assert "<h1>Show · 笔记</h1>" in page
    assert ('<span class="date">2026-02-01</span><span class="name">可读的标题</span>'
            '<span class="kind">笔记</span>') in page
    assert "raw_file_name" not in page.split("<main")[1].split("</main>")[0].replace("raw_file_name.md", "")


def test_报告列表显示标题和类型(vault):
    _seed_report(vault)
    page = _get(_client(), "/read/r/").get_data(as_text=True)
    assert '<span class="name">报告A</span><span class="kind">报告</span>' in page


def test_有目录的页面上高亮照常_返回的正文带锚点和折叠元信息(vault):
    mtime = _note_with_sections(vault, 3)
    c = _client()
    page = _get(c, "/read/f/" + NOTE).get_data(as_text=True)
    assert "toc-side" in page and f'data-mtime="{mtime}"' in page
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="第2节的内容", before="")
    assert r.status_code == 200, r.get_json()
    html = r.get_json()["html"]
    assert "<mark>第2节的内容</mark>" in html and '<h2 id="第2节">' in html and 'class="docmeta"' in html
    assert "==第2节的内容==" in _note_path(vault).read_text(encoding="utf-8")
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=r.get_json()["mtime"], text="第2节的内容", remove=True)
    assert r.status_code == 200, r.get_json()


def test_节目文件夹页上高亮主页_换回来的正文和页面排法一致(vault):
    show = _seed_episode(vault)
    home = show / "Show.md"
    home.write_text("# Show\n\n> 共 1 期\n\n## 节目总结\n\n一档好节目。\n\n## 全部单集（共 1 期）\n\n"
                    "- [第一期](<notes/20260110 第一期.md>)\n", encoding="utf-8")
    c = _client()
    page = _get(c, "/read/f/Show/").get_data(as_text=True)
    art = page[page.index("<article"):page.index("</article>")]
    assert 'data-view="home"' in art and "全部单集" not in art and "<h1" not in art
    r = _post(c, "/read/api/highlight", path="Show/Show.md", mtime=_mt(home), text="好节目", view="home")
    assert r.status_code == 200, r.get_json()
    html = r.get_json()["html"]
    assert "<mark>好节目</mark>" in html and "全部单集" not in html and "<h1" not in html
    # 直接打开主页文件时照原样排
    page = _get(c, "/read/f/Show/Show.md").get_data(as_text=True)
    assert "全部单集" in page


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def test_演示配图只给紧挨着演示的assets文件夹里的图片(vault):
    out = _seed_report(vault)
    assets = out / "报告A.deck.assets"
    assets.mkdir()
    (assets / "slide-1.png").write_bytes(PNG)
    (assets / "notes.md").write_text("不是图片", encoding="utf-8")
    (assets / "x.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    orphan = out / "没有演示.deck.assets"
    orphan.mkdir()
    (orphan / "slide-1.png").write_bytes(PNG)
    (vault / "secret.png").write_bytes(PNG)
    c = _client()

    r = _get(c, "/read/r/报告A.deck.assets/slide-1.png")
    assert r.status_code == 200 and r.data == PNG and r.headers["Content-Type"] == "image/png"
    # 演示页里的相对路径 x.deck.assets/slide-1.png 解析到的正是上面这条
    page = _get(c, "/read/r/报告A.deck.html")
    assert "img-src 'self'" in page.headers["Content-Security-Policy"]

    assert _get(c, "/read/r/报告A.deck.assets/notes.md").status_code == 404, "非图片不给"
    assert _get(c, "/read/r/报告A.deck.assets/x.html").status_code == 404, "非图片不给"
    assert _get(c, "/read/r/没有演示.deck.assets/slide-1.png").status_code == 404, "旁边没有同名演示的不给"
    assert _get(c, "/read/r/报告A.deck.assets/").status_code == 404
    for bad in ("/read/r/报告A.deck.assets/../../secret.png",
                "/read/r/报告A.deck.assets/%2e%2e/%2e%2e/secret.png",
                "/read/r/报告A.deck.assets/..%2f..%2fsecret.png"):
        assert c.get(bad).status_code == 404, bad


def test_manifest_里的笔记路径指到库外时不往那儿写(vault):
    show = _seed_episode(vault)
    outside = vault / "outside.json"
    outside.write_text('{"ok": true}', encoding="utf-8")
    (show / ".manifest.json").write_text(json.dumps({"entries": {"e1": {
        "ok": True, "note_relative_path": "../../outside.json",
        "speech_relative_path": "speech/20260110_第一期.md"}}}), encoding="utf-8")
    speech = show / "speech" / "20260110_第一期.md"
    r = _post(_client(), "/read/api/highlight", path="Show/speech/20260110_第一期.md", mtime=_mt(speech),
              text="Hello world")
    assert r.status_code == 200, r.get_json()
    assert outside.read_text(encoding="utf-8") == '{"ok": true}'
    assert "==Hello world==" in speech.read_text(encoding="utf-8")


def test_选中文字前后有一长串星号时不会卡住():
    import time
    rx = reader._selection_regex("x y")
    t = time.monotonic()
    assert rx.search("*" * 60 + "y z") is None
    assert time.monotonic() - t < 0.5


def test_从报告摘录时出处链接按库根算(vault):
    out = _seed_report(vault)
    rep = out / "报告A.md"
    r = _post(_client(), "/read/api/excerpt", path="@r/报告A.md", mtime=_mt(rep), text="降了十倍")
    assert r.status_code == 200, r.get_json()
    book = (vault / "Spark" / "摘录.md").read_text(encoding="utf-8")
    assert "[[output/报告A|报告 · 报告A]]" in book
    assert "@r" not in book


def test_代码块里的文字不能高亮(vault):
    mtime = _write_note(vault, "正文一句。\n\n```python\nprint(x)\n```\n\n行内 `print(y)` 代码。\n")
    c = _client()
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="print(x)")
    assert r.status_code == 400 and "代码" in r.get_json()["error"]
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="print(y)")
    assert r.status_code == 400
    assert "==" not in _note_path(vault).read_text(encoding="utf-8")
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="正文一句")
    assert r.status_code == 200, r.get_json()


def test_路径带空字节_和_nth_不是数字时不是500(vault):
    mtime = _write_note(vault, "一句。\n")
    c = _client()
    assert c.get("/read/f/Show/notes/%00x.md").status_code == 404
    r = _post(c, "/read/api/highlight", path=NOTE, mtime=mtime, text="一句", remove=True, nth="x")
    assert r.status_code == 400


def test_文件不是UTF8时高亮给出可读的错误(vault):
    p = _note_path(vault)
    p.write_bytes("# 第一期\n\n这是一句。\n".encode("utf-8") + b"\xff\xfe bad bytes\n")
    r = _post(_client(), "/read/api/highlight", path=NOTE, mtime=_mt(p), text="这是一句")
    assert r.status_code == 400
    assert "UTF-8" in r.get_json()["error"]
    assert b"\xff\xfe" in p.read_bytes()   # 文件没被改写


def test_目录篇数短时间内缓存_不每次都走整个目录(vault, monkeypatch):
    show = vault / "Spark" / "Show"
    reader._COUNT_CACHE.clear()
    calls = []
    real_walk = os.walk

    def counting_walk(path, *a, **k):
        calls.append(path)
        return real_walk(path, *a, **k)

    monkeypatch.setattr(reader.os, "walk", counting_walk)
    first = reader._count_md(str(show))
    second = reader._count_md(str(show))
    assert first == second and first[0] >= 1
    assert len(calls) == 1
    reader._COUNT_CACHE.clear()


def test_表格短词列不折行_三列以上手机上排成卡片():
    _, out, _ = reader._render("| 判断 | 结论 | 依据 |\n|---|---|---|\n| C1 很长很长的一句判断内容 | 尚无定论 | 一大段依据文字放在这里 |\n",
                               "/tmp")
    assert '<table class="stack">' in out
    assert '<td class="nw" data-label="结论">尚无定论</td>' in out
    assert '<td data-label="依据">' in out and '<td>C1' in out
    _, two, _ = reader._render("| a | b |\n|---|---|\n| 1 | 2 |\n", "/tmp")
    assert "<table>" in two and "nw" not in two


def _clip_file(folder, name, title, clipped, tags, tldr=""):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        f'---\ntitle: "{title}"\nsource: "新智元"\nclipped: {clipped}\ntags: {json.dumps(tags, ensure_ascii=False)}\n'
        f'tldr: "{tldr}"\n---\n\n# {title}\n\n## 正文\n\n![](attachments/0123456789abcdef.png)\n\n正文。\n', encoding="utf-8")


def test_剪藏专页_按标签分组_首页排第一(vault):
    clips = vault / "Spark" / "剪藏"
    _clip_file(clips, "20261101_甲.md", "甲文章", "2026-11-01", ["机器人", "触觉"], "甲的一句话")
    _clip_file(clips, "20261102_乙.md", "乙文章", "2026-11-02", ["机器人"])
    _clip_file(clips, "20261103_丙.md", "丙文章", "2026-11-03", ["芯片"])
    (clips / "attachments").mkdir()
    (clips / "attachments" / "0123456789abcdef.png").write_bytes(b"\x89PNG")
    os.utime(vault / "Spark" / "Show" / "Show.md", (2e9, 2e9))      # 节目更新得更晚，剪藏也排第一
    c = _client()
    home = _get(c, "/read/").get_data(as_text=True)
    assert home.index("剪藏") < home.index(">Show<")
    page = _get(c, "/read/f/剪藏/").get_data(as_text=True)
    assert "共 3 篇" in page and "机器人 2" in page and "触觉 1" in page
    assert page.index("机器人<span") < page.index("其他<span")          # 两篇以上的标签成组，丙在「其他」
    assert page.index("乙文章") < page.index("甲文章")                   # 组里新存的在前
    assert "甲的一句话" in page and "新智元" in page
    one = _get(c, "/read/f/剪藏/?tag=触觉").get_data(as_text=True)
    assert "甲文章" in one and "乙文章" not in one and 'aria-current="page">触觉 1' in one
    art = _get(c, "/read/f/剪藏/20261101_甲.md").get_data(as_text=True)
    assert 'src="attachments/0123456789abcdef.png"' in art
    assert _get(c, "/read/f/剪藏/attachments/0123456789abcdef.png").status_code == 200


def test_Mac应用的书架接口(vault):
    c = _client()
    shows = c.get("/read/api/library").get_json()["shows"]
    assert [s["rel"] for s in shows] == ["Show"]
    place = c.get("/read/api/items?place=Show").get_json()
    item = place["items"][0]
    assert item["date"] == "2026-01-10" and item["read"] is False
    assert [f["label"] for f in item["files"]] == ["笔记", "整理稿"]
    assert c.get(item["files"][0]["url"]).status_code == 200
    assert c.get("/read/api/items?place=../..").status_code == 404
    assert c.get("/read/api/items?place=latest").get_json()["items"]
    found = c.get(urllib.parse.quote("/read/api/search?q=hello world", safe="/?=")).get_json()["items"]
    assert found and "Hello world" in found[0]["snippet"]


def test_表格只有表头时手机上不收成卡片():
    _, out, _ = reader._render("| 判断 | 结论 | 依据 |\n|---|---|---|\n", "/tmp")
    assert "<table>" in out and "stack" not in out


def test_不折行的列太多时留给长列地方():
    head = "|" + "|".join(f"列{i}" for i in range(6)) + "|\n|---|---|---|---|---|---|\n"
    row = "|" + "|".join(["一二三四五六七八"] * 5) + "|" + "长" * 60 + "|\n"
    _, out, _ = reader._render(head + row, "/tmp")
    assert out.count('<td class="nw"') == 2
    _, few, _ = reader._render("|a|b|c|\n|---|---|---|\n|尚无定论|成立|" + "长" * 60 + "|\n", "/tmp")
    assert few.count('<td class="nw"') == 2


def test_math_rendered_as_katex_spans():
    md = ("# T\n\nkey $k_i \\in \\reals^{d_k}$ and $n$ people, $n^2$ 复杂度。\n\n"
          "$$\nW = \\sum_{i=1}^{M} v_i k_i\\transpose\n$$\n\nend")
    out = reader.render_markdown(md, "/nonexistent")[1]
    assert '<span class="math">\\(k_i \\in \\reals^{d_k}\\)</span>' in out, "下标的 _ 不被当成斜体"
    assert '<span class="math">\\(n\\)</span>' in out and '<span class="math">\\(n^2\\)</span>' in out
    assert '<div class="math">$$W = \\sum_{i=1}^{M} v_i k_i\\transpose$$</div>' in out
    assert "<p><div" not in out, "单独成行的公式块不套 <p>"


def test_dollar_amounts_and_code_are_not_math():
    md = ("prices $5-$10 today, a $100BN model and $10M+ packages $ here.\n\n"
          "routes/_app.podcast.$podcastSlug.$podcastUuid\n\n"
          "cost $900 billion a year, is a$\n\n"
          "code `$x_1$` stays\n\n```\n$y_2$\n```\n")
    out = reader.render_markdown(md, "/nonexistent")[1]
    assert 'class="math"' not in out


def test_math_page_loads_katex_only_when_needed(vault):
    show = vault / "Spark" / "Show"
    (show / "notes" / "math.md").write_text("# M\n\n$x^2$\n", encoding="utf-8")
    c = _client()
    with_math = _get(c, "/read/f/Show/notes/math.md").get_data(as_text=True)
    assert "katex.min.js" in with_math and "math.js" in with_math
    plain = _get(c, "/read/f/Show/notes/20260110 第一期.md").get_data(as_text=True)
    assert "katex.min.js" not in plain
    assert _get(c, "/read/static/katex/katex.min.js").status_code == 200


def test_短文章每段都有译文也按对照排_中文文章里的引用不算(vault):
    sub = vault / "Spark" / "信息跟进" / "短新闻"
    sub.mkdir(parents=True)
    head = "# News\n\n- 来源：X\n\n## 小结\n\n**一句话。**\n\n- 要点\n\n## 原文\n\n"
    (sub / "20261129_two.md").write_text(head + "First paragraph.\n\n> 第一段译文。\n\nSecond one.\n\n> 第二段译文。\n", encoding="utf-8")
    (sub / "20261129_half.md").write_text(head + "First paragraph.\n\n> 第一段译文。\n\nSecond one, not translated.\n", encoding="utf-8")
    folder = vault / "Spark" / "剪藏"
    folder.mkdir(parents=True)
    (folder / "20261129_zh.md").write_text("# 中文\n\n这是一段中文正文。\n\n> 一句中文引用。\n", encoding="utf-8")
    c = _client()
    assert _get(c, "/read/f/信息跟进/短新闻/20261129_two.md").get_data(as_text=True).count('class="pair"') == 2
    # 小结里「一句话后面跟引用」不排成对照，只有原文一节排
    (sub / "20261129_q.md").write_text(head.replace("- 要点", "一句小结里的话。\n\n> 小结里的引用。") + "First paragraph.\n\n> 第一段译文。\n", encoding="utf-8")
    assert _get(c, "/read/f/信息跟进/短新闻/20261129_q.md").get_data(as_text=True).count('class="pair"') == 1
    assert 'class="pair"' not in _get(c, "/read/f/信息跟进/短新闻/20261129_half.md").get_data(as_text=True), "有一段没译文：不算"
    assert 'class="pair"' not in _get(c, "/read/f/剪藏/20261129_zh.md").get_data(as_text=True), "中文段落后面的引用不是译文"


def test_translated_clip_renders_as_pairs_but_quotes_in_chinese_clip_do_not(vault):
    folder = vault / "Spark" / "剪藏"
    folder.mkdir(parents=True)
    pairs = "\n\n".join(f"English paragraph {i}.\n\n> 第 {i} 段译文。" for i in range(4))
    (folder / "20261109_en.md").write_text(f"# En\n\n## 正文\n\n{pairs}\n\n- item\n\n> - 条目\n", encoding="utf-8")
    (folder / "20261109_zh.md").write_text(
        "# 中文\n\n## 正文\n\n第一段。\n\n> 引用一句。\n\n第二段。\n\n> 再引用。\n\n第三段。\n\n> 又一句。\n\n"
        + "\n\n".join(f"普通段落 {i}。" for i in range(10)) + "\n", encoding="utf-8")
    c = _client()
    en = _get(c, "/read/f/剪藏/20261109_en.md").get_data(as_text=True)
    assert en.count('class="pair"') == 4
    zh = _get(c, "/read/f/剪藏/20261109_zh.md").get_data(as_text=True)
    assert 'class="pair"' not in zh, "配对不到三成的不当对照稿"


def test_clip_items_carry_tags_published_and_tldr(vault):
    folder = vault / "Spark" / "剪藏"
    folder.mkdir(parents=True)
    (folder / "20261109_a.md").write_text(
        '---\ntitle: "A"\nsource: "S"\npublished: 2026-10-01\nclipped: 2026-11-09\ntags: ["AI芯片", "OpenAI"]\n'
        'tldr: "一句话"\n---\n\n# A\n', encoding="utf-8")
    items = _get(_client(), "/read/api/items?place=clips").json["items"]
    assert items[0]["tags"] == ["AI芯片", "OpenAI"] and items[0]["published"] == "2026-10-01"
    assert items[0]["snippet"] == "一句话" and items[0]["date"] == "2026-11-09"


def test_retitle_clip_changes_title_lines_only(vault):
    folder = vault / "Spark" / "剪藏"
    folder.mkdir(parents=True)
    f = folder / "20261109_a.md"
    f.write_text('---\ntitle: "旧名"\nsource: "S"\n---\n\n# 旧名\n\n正文里的 # 旧名 不动\n', encoding="utf-8")
    c = _client()
    page = _get(c, "/read/f/剪藏/20261109_a.md").get_data(as_text=True)
    mtime = re.search(r'data-mtime="([^"]+)"', page).group(1)
    r = c.post("/read/api/retitle", json={"path": "剪藏/20261109_a.md", "title": "新名 \"带引号\"", "mtime": mtime})
    assert r.status_code == 200 and r.json["title"] == '新名 "带引号"'
    assert f.read_text(encoding="utf-8") == '---\ntitle: "新名 \\"带引号\\""\nsource: "S"\n---\n\n# 新名 "带引号"\n\n正文里的 # 旧名 不动\n'
    assert "新名" in (folder / "索引.md").read_text(encoding="utf-8")
    assert c.post("/read/api/retitle", json={"path": "剪藏/20261109_a.md", "title": "x", "mtime": mtime}).status_code == 409
    assert c.post("/read/api/retitle", json={"path": "Show/Show.md", "title": "x"}).status_code == 400
    assert c.post("/read/api/retitle", json={"path": "剪藏/20261109_a.md", "title": " "}).status_code == 400


def test_delete_moves_clip_and_review_to_trash(vault, tmp_path, monkeypatch):
    from core import remote_tasks
    trash = tmp_path / "Trash"
    monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(trash))
    clips_dir = vault / "Spark" / "剪藏"
    clips_dir.mkdir(parents=True)
    (clips_dir / "20261109_a.md").write_text('---\ntitle: "要删的"\n---\n\n# 要删的\n', encoding="utf-8")
    (clips_dir / "20261109_b.md").write_text('---\ntitle: "留着的"\n---\n\n# 留着的\n', encoding="utf-8")
    review = vault / "output" / "复盘"
    review.mkdir(parents=True)
    (review / "复盘_1.md").write_text("# 复盘\n", encoding="utf-8")
    c = _client()
    r = c.post("/read/api/delete", json={"path": "剪藏/20261109_a.md"})
    assert r.status_code == 200 and r.json["ok"]
    assert not (clips_dir / "20261109_a.md").exists() and (trash / "20261109_a.md").exists()
    index = (clips_dir / "索引.md").read_text(encoding="utf-8")
    assert "留着的" in index and "要删的" not in index
    assert c.post("/read/api/delete", json={"path": "@r/复盘/复盘_1.md"}).status_code == 200
    assert (trash / "复盘_1.md").exists()
    # 别的文件夹的不能删；删过的再删是找不到
    (vault / "Show").mkdir(exist_ok=True)
    (vault / "Show" / "Show.md").write_text("# Show\n", encoding="utf-8")
    assert c.post("/read/api/delete", json={"path": "Show/Show.md"}).status_code == 400
    assert (vault / "Show" / "Show.md").exists()
    assert c.post("/read/api/delete", json={"path": "剪藏/20261109_a.md"}).status_code == 400


def test_reading_panel_has_line_and_paragraph_spacing(vault):
    (vault / "Show").mkdir(exist_ok=True)
    (vault / "Show" / "Show.md").write_text("# Show\n\n正文\n", encoding="utf-8")
    page = _get(_client(), "/read/f/Show/Show.md").get_data(as_text=True)
    for key, value in [("line-gap", "tight"), ("line-gap", "looser"), ("para-gap", "standard"), ("para-gap", "loose")]:
        assert f'data-{key}="{value}"' in page
    js = (Path(__file__).resolve().parent.parent / "static" / "common" / "read-prefs.js").read_text(encoding="utf-8")
    assert "LINE_GAPS" in js and "PARA_GAPS" in js


def test_clip_image_remove_and_retry(vault, monkeypatch):
    from core import clips as core_clips, sources
    folder = vault / "Spark" / "剪藏"
    (folder / "attachments").mkdir(parents=True)
    remote = "https://img.example.com/p/1.png"
    src = core_clips.local_name(remote)
    other = "attachments/0123456789abcdef.jpg"
    f = folder / "20261109_a.md"
    f.write_text(f'---\ntitle: "A"\nurl: "https://example.com/post"\n---\n\n# A\n\n## 正文\n\n第一段\n\n![]({src})\n\n'
                 f'![图二]({other})\n\n第二段\n', encoding="utf-8")
    c = _client()

    def mtime():
        return re.search(r'data-mtime="([^"]+)"', _get(c, "/read/f/剪藏/20261109_a.md").get_data(as_text=True)).group(1)

    monkeypatch.setattr(sources, "http_get", lambda url, **kw: f'<p><img data-src="{remote}"></p>'.encode())
    got = {}

    def download(images, root=""):
        got.update(images)
        for key in images:
            (vault / key).write_bytes(b"png")
        return len(images), 0

    monkeypatch.setattr(core_clips, "download_images", download)
    r = c.post("/read/api/clip_image", json={"path": "剪藏/20261109_a.md", "src": src, "action": "retry", "mtime": mtime()})
    assert r.status_code == 200 and got == {f"Spark/剪藏/{src}": remote} and (folder / src).exists()
    r = c.post("/read/api/clip_image", json={"path": "剪藏/20261109_a.md", "src": other, "action": "retry", "mtime": mtime()})
    assert r.status_code == 400 and "找不到这张图" in r.json["error"]
    r = c.post("/read/api/clip_image", json={"path": "剪藏/20261109_a.md", "src": other, "action": "remove", "mtime": mtime()})
    assert r.status_code == 200 and "图二" not in r.json["html"]
    assert f.read_text(encoding="utf-8").endswith(f"第一段\n\n![]({src})\n\n第二段\n")
    for bad in ({"src": "../x.jpg", "action": "remove"}, {"src": other, "action": "remove"}, {"src": src, "action": "x"}):
        assert c.post("/read/api/clip_image", json=dict(bad, path="剪藏/20261109_a.md")).status_code == 400, bad
    assert c.post("/read/api/clip_image", json={"path": "Show/Show.md", "src": src, "action": "remove"}).status_code == 400


def test_article_images_fills_missing_from_sources_table(vault, monkeypatch):
    """打开文章时本地没有的图：POST /api/article/images 按来源表补下，文章文件不动。"""
    from core import clips as core_clips, sources
    folder = vault / "Spark" / "信息跟进" / "AI Insider"
    folder.mkdir(parents=True)
    names = ["0123456789abcdef.png", "1111111111111111.jpg", "2222222222222222.webp"]
    f = folder / "20261101_A.md"
    f.write_text('---\ntitle: "A"\n---\n\n# A\n\n' + "\n\n".join(f"![](attachments/{n})" for n in names) + "\n",
                 encoding="utf-8")
    before = f.read_bytes()
    core_clips.add_image_sources(str(folder), {n: f"https://img.example.com/{n}" for n in names[:2]})
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: got.append(url) or b"img")
    c = _client()
    r = c.post("/read/api/article/images", json={"path": "信息跟进/AI Insider/20261101_A.md"})
    assert r.status_code == 200, r.json
    assert sorted(r.json["downloaded"]) == [f"attachments/{n}" for n in names[:2]]
    assert r.json["failed"] == [] and r.json["missing_source"] == [f"attachments/{names[2]}"]
    assert sorted(got) == [f"https://img.example.com/{n}" for n in names[:2]]
    assert (folder / "attachments" / names[0]).read_bytes() == b"img" and f.read_bytes() == before
    assert c.post("/read/api/article/images", json={"path": "Show/Show.md"}).status_code == 400
    assert c.post("/read/api/article/images", json={"path": "../x.md"}).status_code == 400
    js = (Path(__file__).resolve().parent.parent / "apps" / "read" / "static" / "reader.js").read_text(encoding="utf-8")
    assert "/article/images" in js and "dataset.reloaded" in js   # 阅读页先补图，补不到才显示重新下载


def test_reader_js_local_image_key_ignores_reload_query_and_reensures():
    """补下以后重新加载的图 src 带 ?t=…：还认得是本地图（有「删除」）；正文换过以后补图重新问一次。"""
    import shutil
    import subprocess
    js = (Path(__file__).resolve().parent.parent / "apps" / "read" / "static" / "reader.js").read_text(encoding="utf-8")
    assert js.count("getAttribute('src')") == 1 and "localKey(img.getAttribute('src'))" in js   # 只有一处认本地图
    post = js[js.index("async function post("):js.index("const isClip")]
    assert post.index("ensured = null") < post.index("setupImages()")
    if not shutil.which("node"):
        pytest.skip("没有 node，下面跑不了")
    helper = re.search(r"  const localKey = raw => \{.*?\n  \};\n", js, re.S).group(0)
    probe = helper + ("console.log(JSON.stringify(['attachments/0123456789abcdef.png', "
                      "'attachments/0123456789abcdef.png?t=1795000000000', 'attachments/0123456789abcdef.png?x=1', "
                      "'https://a.com/attachments/0123456789abcdef.png', null].map(localKey)));")
    out = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ["attachments/0123456789abcdef.png", "attachments/0123456789abcdef.png", "", "", ""]


def test_quoted_original_pairs_with_quoted_translation():
    md = "\n\n".join(f"Para {i} in English.\n\n> 第{i}段" for i in range(3)) + \
        "\n\n> A famous quote.\n\n> 一句名言。\n\n> Another quote.\n\n> still english"
    out = reader.render_markdown(md, "/nonexistent", bilingual=None)[1]
    assert out.count('class="pair"') == 4
    assert '<div class="orig"><blockquote>\n<p>A famous quote.</p>' in out
    assert "<p>Another quote.</p>" in out and out.count("<blockquote>") == 4 + 0, "英文跟英文的引用不配对"


def test_逐条翻译的列表项也排成对照():
    """「01. xxx」后面跟「> 01. 译文」：每条单独成一个列表加一个引用，要配成一对（server._LIST_PAIR_RE），
    不然行距很大、译文左边的竖线一段一段断开。嵌套列表、后面引用里不是列表的，不配"""
    items = "\n\n".join(f"0{i}. item {i} in English\n\n> 0{i}. 第{i}条" for i in range(1, 5))
    md = "Intro paragraph here.\n\n> 开头一段。\n\n" + items + "\n\nAnother para.\n\n> 另一段。"
    out = reader.render_markdown(md, "/nonexistent", bilingual=None)[1]
    assert out.count('class="pair pair-item"') == 4 and out.count('class="pair"') == 2
    assert '<div class="pair pair-item"><div class="orig"><ol start="2">\n<li>item 2 in English</li>\n</ol></div>' \
           '<div class="tr"><ol start="2">\n<li>第2条</li>\n</ol>\n</div></div>' in out
    assert "<blockquote>" not in out
    # 引用里不是列表（一句评论）：不配；嵌套列表：不配
    md2 = "\n\n".join(f"Para {i}.\n\n> 第{i}段" for i in range(3)) + "\n\n- a\n    - b\n\n> - 甲\n\n- c\n\n> 一句评论"
    out2 = reader.render_markdown(md2, "/nonexistent", bilingual=True)[1]
    assert 'class="pair pair-item"' not in out2 and out2.count("<blockquote>") == 2
    # 引用里先是列表、后面还有一段文字：引用不只是译文，不配；引用里的列表是嵌套的：不配
    md3 = "\n\n".join(f"Para {i}.\n\n> 第{i}段" for i in range(3)) + \
        "\n\n1. one\n\n> 1. 一\n>\n> 这是一句评论。\n\n2. two\n\n> 2. 二\n>     - 嵌套"
    out3 = reader.render_markdown(md3, "/nonexistent", bilingual=True)[1]
    assert 'class="pair pair-item"' not in out3 and out3.count("<blockquote>") == 2, out3


def test_只有列表项对照的文章也用宽版(vault):
    """_file_page 按正文里有没有 class="pair 开头的对子决定宽版（左右对照），pair-item 也算"""
    items = "\n\n".join(f"0{i}. item {i} in English\n\n> 0{i}. 第{i}条" for i in range(1, 5))
    _clip(vault, _CLIP.split("## 正文")[0] + "## 正文\n\n" + items + "\n\n[阅读原文](https://example.com/a)\n")
    page = _get(_client(), "/read/f/剪藏/20261115_a.md").get_data(as_text=True)
    assert 'class="pair pair-item"' in page and 'class="pair"' not in page
    assert '<main class="wide' in page


_CLIP = ('---\ntitle: "批注测试"\nurl: "https://example.com/a"\nsource: "例子"\n---\n\n# 批注测试\n\n## 正文\n\n'
         '第一段有**重要的话**和别的字。\n\n## 小节\n\n第二段已经==划过的==后面。\n\n[阅读原文](https://example.com/a)\n')


def _clip(vault, text=_CLIP):
    folder = vault / "Spark" / "剪藏"
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "20261115_a.md"
    f.write_text(text, encoding="utf-8")
    return f


def test_clip_notes_are_footnotes_like_phone(vault):
    f = _clip(vault)
    c = _client()
    mtime = lambda: c.get("/read/f/剪藏/20261115_a.md").get_data(as_text=True).split('data-mtime="')[1].split('"')[0]
    r = c.post("/read/api/note", json={"path": "剪藏/20261115_a.md", "mtime": mtime(), "text": "重要的话和别的",
                                       "before": "第一段有", "note": "第一条\n批注"})
    assert r.status_code == 200, r.json
    text = f.read_text(encoding="utf-8")
    assert "第一段有==**重要的话**和别的==[^note-1]字。" in text and text.endswith("[^note-1]: 第一条 批注\n")
    # 页面上是不带字的小气泡，文末那行不显示
    assert 'class="note-ref" data-note="1"' in r.json["html"] and "[^note-1]" not in r.json["html"]
    # 点已有的划线加批注
    r = c.post("/read/api/note", json={"path": "剪藏/20261115_a.md", "mtime": mtime(), "text": "划过的", "nth": 0, "note": "第二条"})
    assert r.status_code == 200 and "==划过的==[^note-2]后面" in f.read_text(encoding="utf-8")
    # 批注号跨在中间也能照页面上的字找到原文
    r = c.post("/read/api/highlight", json={"path": "剪藏/20261115_a.md", "mtime": mtime(), "text": "划过的后面", "before": "第二段已经"})
    assert r.status_code == 400   # 和已有的划线重叠
    # 改、删
    assert c.post("/read/api/note", json={"path": "剪藏/20261115_a.md", "id": 1, "note": "改过"}).status_code == 200
    assert "[^note-1]: 改过\n" in f.read_text(encoding="utf-8")
    assert c.post("/read/api/note", json={"path": "剪藏/20261115_a.md", "id": 2, "remove": True}).status_code == 200
    text = f.read_text(encoding="utf-8")
    assert "note-2" not in text and "==划过的==后面" in text
    # 撤销回到删之前
    assert c.post("/read/api/undo", json={"path": "剪藏/20261115_a.md"}).status_code == 200
    assert "[^note-2]: 第二条" in f.read_text(encoding="utf-8")
    assert c.post("/read/api/undo", json={"path": "剪藏/20261115_a.md"}).status_code == 400
    # 节目文件夹的总览页是生成的列表，不能批注
    (vault / "Show").mkdir(exist_ok=True)
    (vault / "Show" / "Show.md").write_text("# Show\n\n一段话\n", encoding="utf-8")
    assert c.post("/read/api/note", json={"path": "Show/Show.md", "text": "一段话", "note": "x"}).status_code == 400


def test_clip_reflection_card_and_reading_notes(vault):
    f = _clip(vault, _CLIP + "\n[^note-1]: 旧批注\n")
    f.write_text(f.read_text(encoding="utf-8").replace("==划过的==", "==划过的==[^note-1]"), encoding="utf-8")
    c = _client()
    page = c.get("/read/f/剪藏/20261115_a.md").get_data(as_text=True)
    assert 'class="reflection"' in page and "写读后感" in page
    r = c.post("/read/api/reflection", json={"path": "剪藏/20261115_a.md", "text": "# 想法一\n第二行"})
    assert r.status_code == 200
    text = f.read_text(encoding="utf-8")
    # 在「阅读原文」后面、批注脚注前面；以 # 开头的行加反斜杠
    assert text.index("[阅读原文]") < text.index("## 读后感\n\n\\# 想法一\n第二行") < text.index("[^note-1]: 旧批注")
    assert "改读后感" in r.json["html"] and r.json["html"].count("读后感</h2>") == 1
    notes = c.get("/read/notes").get_data(as_text=True)
    assert "批注测试" in notes and "旧批注" in notes and "# 想法一" in notes and "复制成 Markdown" in notes
    assert "&gt; 划过的" in notes   # Markdown 里划线是引用
    # 清空读后感
    c.post("/read/api/reflection", json={"path": "剪藏/20261115_a.md", "text": ""})
    assert "## 读后感" not in f.read_text(encoding="utf-8")


def test_clip_star_and_pin_in_front_matter(vault):
    f = _clip(vault)
    c = _client()
    assert c.post("/read/api/flag", json={"path": "剪藏/20261115_a.md", "key": "starred", "on": True}).status_code == 200
    assert c.post("/read/api/flag", json={"path": "剪藏/20261115_a.md", "key": "pinned", "on": True}).status_code == 200
    assert "starred: true\npinned: true\n---" in f.read_text(encoding="utf-8")
    item = c.get("/read/api/items?place=clips").json["items"][0]
    assert item["starred"] and item["pinned"]
    c.post("/read/api/flag", json={"path": "剪藏/20261115_a.md", "key": "starred", "on": False})
    assert "starred" not in f.read_text(encoding="utf-8")
    assert c.post("/read/api/flag", json={"path": "剪藏/20261115_a.md", "key": "title", "on": True}).status_code == 400


def test_clip_reflection_draft_from_marks_and_notes(vault, monkeypatch):
    from apps.read import server as rs
    f = _clip(vault, _CLIP + "\n[^note-1]: 我的看法\n")
    f.write_text(f.read_text(encoding="utf-8").replace("==划过的==", "==划过的==[^note-1]"), encoding="utf-8")
    asked = []
    monkeypatch.setattr(rs, "_draft_model", lambda: ("api", lambda p: asked.append(p) or "  草稿一段  "))
    c = _client()
    assert 'data-draft="1"' in c.get("/read/f/剪藏/20261115_a.md").get_data(as_text=True)
    before = f.read_text(encoding="utf-8")
    r = c.post("/read/api/reflection/draft", json={"path": "剪藏/20261115_a.md"})
    assert r.status_code == 200 and r.json["text"] == "草稿一段"
    assert "文章：批注测试" in asked[0] and "划线1：划过的" in asked[0] and "  我的批注：我的看法" in asked[0]
    assert f.read_text(encoding="utf-8") == before, "草稿不写文件，存不存由人决定"
    # 本机 Ollama 有任务在跑：不起草
    monkeypatch.setattr(rs, "_draft_model", lambda: ("ollama", lambda p: "x"))
    monkeypatch.setattr(rs, "busy_jobs", lambda: 1)
    assert c.post("/read/api/reflection/draft", json={"path": "剪藏/20261115_a.md"}).status_code == 409
    # 没配模型：卡上不给起草，接口说清楚
    monkeypatch.setattr(rs, "_draft_model", lambda: (None, None))
    assert 'data-draft' not in c.get("/read/f/剪藏/20261115_a.md").get_data(as_text=True)
    assert "没配好模型" in c.post("/read/api/reflection/draft", json={"path": "剪藏/20261115_a.md"}).json["error"]


def test_clip_reflection_draft_needs_marks(vault, monkeypatch):
    from apps.read import server as rs
    _clip(vault, _CLIP.replace("==划过的==", "划过的"))
    monkeypatch.setattr(rs, "_draft_model", lambda: ("api", lambda p: "x"))
    c = _client()
    assert 'data-draft' not in c.get("/read/f/剪藏/20261115_a.md").get_data(as_text=True)
    r = c.post("/read/api/reflection/draft", json={"path": "剪藏/20261115_a.md"})
    assert r.status_code == 400 and "没有划线" in r.json["error"]
    assert c.post("/read/api/reflection/draft", json={"path": "Show/notes/20260110 第一期.md"}).status_code == 400


def test_track_articles_carry_origin_and_saved(vault):
    sub = vault / "Spark" / "信息跟进" / "博客"
    (sub / "notes").mkdir(parents=True)
    (sub / "notes" / "20261110 新文章.md").write_text("# 新文章\n\n要点。\n", encoding="utf-8")
    (sub / "notes" / "20261109 旧文章.md").write_text("# 旧文章\n\n要点。\n", encoding="utf-8")
    (sub / ".manifest.json").write_text(json.dumps({"entries": {
        "a": {"ok": True, "note_relative_path": "notes/20261110 新文章.md",
              "entry": {"title": "新文章", "url": "https://example.com/new", "publish_date": "20261110"}},
        "b": {"ok": True, "note_relative_path": "notes/20261109 旧文章.md",
              "entry": {"title": "旧文章", "url": "https://example.com/a", "publish_date": "20261109"}}}}),
        encoding="utf-8")
    _clip(vault)   # 已存的剪藏 url 是 https://example.com/a
    c = _client()
    items = {i["title"]: i for i in c.get("/read/api/items?place=信息跟进/博客").json["items"]}
    assert items["新文章"]["origin"] == "https://example.com/new" and items["新文章"]["saved"] is False
    assert items["旧文章"]["saved"] is True
    latest = {i["title"]: i for i in c.get("/read/api/items?place=latest").json["items"]}
    assert latest["新文章"]["origin"] == "https://example.com/new"
    # 别的节目没有原文链接这一项
    assert all("origin" not in i for i in c.get("/read/api/items?place=Show").json["items"])


def test_speech_notes_reflection_undo_and_reading_notes_like_clips(vault):
    """整理稿、会议资料这些跟剪藏一样能批注、写读后感、撤销，读书笔记页也列出来。"""
    f = vault / "Spark" / "Show" / "speech" / "20260110_第一期.md"
    rel = "Show/speech/20260110_第一期.md"
    c = _client()
    mtime = lambda: c.get("/read/f/" + rel).get_data(as_text=True).split('data-mtime="')[1].split('"')[0]
    page = c.get("/read/f/" + rel).get_data(as_text=True)
    assert 'data-notes="true"' in page and 'class="reflection"' in page
    r = c.post("/read/api/note", json={"path": rel, "mtime": mtime(), "text": "你好，世界", "before": "", "note": "开场"})
    assert r.status_code == 200, r.json
    assert "==你好，世界==[^note-1]" in f.read_text(encoding="utf-8")
    assert c.post("/read/api/reflection", json={"path": rel, "text": "记住开场"}).status_code == 200
    assert f.read_text(encoding="utf-8").index("## 读后感") < f.read_text(encoding="utf-8").index("[^note-1]: 开场")
    notes = c.get("/read/notes").get_data(as_text=True)
    assert "第一期" in notes and "Show・整理稿" in notes and "开场" in notes and "记住开场" in notes
    # 划线后的「撤销」能撤回这一下
    before = f.read_text(encoding="utf-8")
    assert c.post("/read/api/highlight", json={"path": rel, "mtime": mtime(), "text": "Second", "before": ""}).status_code == 200
    assert "==Second==" in f.read_text(encoding="utf-8")
    assert c.post("/read/api/undo", json={"path": rel}).status_code == 200
    assert f.read_text(encoding="utf-8") == before
    # 节目主页不出读后感卡
    assert 'class="reflection"' not in _get(c, "/read/f/Show/").get_data(as_text=True)


def test_annotatable_rule_covers_new_kinds_without_per_type_switches():
    from core import annotations as a
    for ok in ("Spark/剪藏/20261115_a.md", "Spark/Show/speech/x.md", "Spark/Show/transcripts/x.md",
               "Spark/Show/notes/x.md", "Spark/信息跟进/某订阅/articles/x.md", "Spark/AI Infra Summit 2026/speech/001_x.md",
               "output/复盘/2026-11 周复盘.md", "output/报告/某报告.md", "Spark/以后新加的类型/x.md"):
        assert a.annotatable(ok), ok
    for no in ("Spark/剪藏/索引.md", "Spark/摘录.md", "Spark/Show/Show.md", "Spark/Show/.cache/x.md",
               "Spark/Show/speech/x.json", "Other/x.md", "Spark/../x.md"):
        assert not a.annotatable(no), no


def test_单集和整理稿也能加星标_收进星标(vault):
    c = _client()
    note = vault / "Spark" / "Show" / "notes" / "20260110 第一期.md"
    speech = vault / "Spark" / "Show" / "speech" / "20260110_第一期.md"
    # 小结本来就有文件头：加一行
    assert c.post("/read/api/flag", json={"path": "Show/notes/20260110 第一期.md", "key": "starred", "on": True}).status_code == 200
    assert "starred: true\n---" in note.read_text(encoding="utf-8")
    # 整理稿没有文件头：补一段；取消后回到原样
    before = speech.read_text(encoding="utf-8")
    assert c.post("/read/api/flag", json={"path": "Show/speech/20260110_第一期.md", "key": "starred", "on": True}).status_code == 200
    assert speech.read_text(encoding="utf-8").startswith("---\nstarred: true\n---\n\n# 第一期")
    starred = c.get("/read/api/items?place=starred").json["items"]
    assert [i["id"] for i in starred] == ["Show/notes/20260110 第一期.md"] and starred[0]["starred"]
    c.post("/read/api/flag", json={"path": "Show/speech/20260110_第一期.md", "key": "starred", "on": False})
    assert speech.read_text(encoding="utf-8") == before
    # 置顶还是只有剪藏能用；节目总览页不能做笔记，也不能加星标
    assert c.post("/read/api/flag", json={"path": "Show/notes/20260110 第一期.md", "key": "pinned", "on": True}).status_code == 400
    assert c.post("/read/api/flag", json={"path": "Show/Show.md", "key": "starred", "on": True}).status_code == 400


def test_剪藏写法的信息文章和剪藏排得一样(vault):
    """同一份剪藏写法的文字，放在剪藏里和放在信息订阅里，对照排版走同一段代码，结果相同。"""
    sub = vault / "Spark" / "信息跟进" / "短新闻"
    sub.mkdir(parents=True)
    clip_dir = vault / "Spark" / "剪藏"
    clip_dir.mkdir(parents=True, exist_ok=True)
    head = "# News\n\n- 来源：X\n\n## 摘要\n\n一句小结里的话。\n\n- 要点一\n\n## 正文\n\n"
    text = head + "First paragraph.\n\n> 第一段译文。\n\n## 小节\n\nSecond one.\n\n> 第二段译文。\n\n[阅读原文](https://example.com/a)\n"
    (sub / "20261129_clip.md").write_text(text, encoding="utf-8")
    (clip_dir / "20261129_clip.md").write_text(text, encoding="utf-8")
    c = _client()
    feed = _get(c, "/read/f/信息跟进/短新闻/20261129_clip.md").get_data(as_text=True)
    clip = _get(c, "/read/f/剪藏/20261129_clip.md").get_data(as_text=True)
    assert feed.count('class="pair"') == clip.count('class="pair"') == 2


# ---- 信息文章（Spark/信息跟进/<订阅>/x.md）跟剪藏走同一套操作：改名、删除、置顶、图片

_FEED_CLIP = ('---\ntitle: "旧名"\nsource: "AI Insider"\nurl: "https://example.com/post"\nclipped: 2026-11-29\n---\n\n'
              '# 旧名\n\n## 摘要\n\n一句话\n\n## 正文\n\n第一段\n\n![图二](attachments/0123456789abcdef.jpg)\n\n第二段\n\n'
              '[阅读原文](https://example.com/post)\n')


def _feed(vault, monkeypatch, text=_FEED_CLIP):
    from core import settings as core_settings
    monkeypatch.setenv(core_settings.SETTINGS_ENV, str(vault / "settings" / "settings.json"))   # 处理记录的锁不碰 ~/.spark
    d = vault / "Spark" / "信息跟进" / "AI Insider"
    d.mkdir(parents=True)
    (d / "20261129_A.md").write_text(text, encoding="utf-8")
    (d / "20261128_B.md").write_text("# B\n\n## 小结\n\n别的\n\n## 原文\n\n正文\n", encoding="utf-8")
    (d / ".manifest.json").write_text(json.dumps({"entries": {
        "e1": {"rank": 1, "entry": {"id": "e1", "title": "旧名", "url": "https://example.com/post", "publish_date": "20261129"},
               "ok": True, "error": None, "relative_path": "20261129_A.md", "summary": {"tldr": "一句话", "body": ""}},
        "e2": {"rank": 2, "entry": {"id": "e2", "title": "B", "url": "https://example.com/b", "publish_date": "20261128"},
               "ok": True, "error": None, "relative_path": "20261128_B.md", "summary": {"tldr": "别的", "body": ""}},
    }}), encoding="utf-8")
    return d


def _rows(d):
    return json.loads((d / ".manifest.json").read_text(encoding="utf-8"))["entries"]


def test_信息文章的阅读页标着是文章_节目稿子不是(vault, monkeypatch):
    _feed(vault, monkeypatch)
    c = _client()
    assert 'data-article="true"' in _get(c, "/read/f/信息跟进/AI Insider/20261129_A.md").get_data(as_text=True)
    assert 'data-article="true"' in _get(c, "/read/f/信息跟进/AI Insider/20261128_B.md").get_data(as_text=True)
    assert 'data-article="false"' in _get(c, "/read/f/Show/notes/20260110 第一期.md").get_data(as_text=True)


def test_信息文章改名_跟上处理记录里的标题(vault, monkeypatch):
    d = _feed(vault, monkeypatch)
    c = _client()
    page = _get(c, "/read/f/信息跟进/AI Insider/20261129_A.md").get_data(as_text=True)
    mtime = re.search(r'data-mtime="([^"]+)"', page).group(1)
    r = c.post("/read/api/retitle", json={"path": "信息跟进/AI Insider/20261129_A.md", "title": "新名", "mtime": mtime})
    assert r.status_code == 200, r.json
    text = (d / "20261129_A.md").read_text(encoding="utf-8")
    assert 'title: "新名"' in text and "\n# 新名\n" in text and (d / "20261129_A.md").exists(), "文件名不动"
    assert _rows(d)["e1"]["entry"]["title"] == "新名" and _rows(d)["e2"]["entry"]["title"] == "B"
    assert not (d / "索引.md").exists()
    # 旧写法（没有文件头）也能改：只改「# 标题」那一行
    page = _get(c, "/read/f/信息跟进/AI Insider/20261128_B.md").get_data(as_text=True)
    mtime = re.search(r'data-mtime="([^"]+)"', page).group(1)
    assert c.post("/read/api/retitle", json={"path": "信息跟进/AI Insider/20261128_B.md", "title": "B2",
                                              "mtime": mtime}).status_code == 200
    assert (d / "20261128_B.md").read_text(encoding="utf-8").startswith("# B2\n\n## 小结\n")
    assert _rows(d)["e2"]["entry"]["title"] == "B2"


def test_信息文章删除_进废纸篓_不再列出也不显示(vault, tmp_path, monkeypatch):
    from apps.summit import tracking
    from core import remote_tasks
    trash = tmp_path / "Trash"
    monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(trash))
    d = _feed(vault, monkeypatch)
    feed_dir = "Spark/信息跟进/AI Insider"
    assert {e["title"] for e in clips.load_clips(str(vault), feed_dir)} == {"旧名", "B"}
    c = _client()
    r = c.post("/read/api/delete", json={"path": "信息跟进/AI Insider/20261129_A.md"})
    assert r.status_code == 200 and r.json["ok"], r.json
    assert not (d / "20261129_A.md").exists() and (trash / "20261129_A.md").read_text(encoding="utf-8") == _FEED_CLIP
    assert _rows(d)["e1"]["deleted"] is True and _rows(d)["e2"]["ok"] is True
    assert [e["title"] for e in clips.load_clips(str(vault), feed_dir)] == ["B"]
    sub = {"folder": str(d), "kind": "rss"}
    assert tracking.find_new(sub, [{"id": "e1", "title": "旧名", "url": "https://example.com/post"}]) == []
    # 简报文件夹、总览页不能删
    brief = vault / "Spark" / "信息跟进" / "简报"
    brief.mkdir()
    (brief / "20261129_简报.md").write_text("# 简报\n", encoding="utf-8")
    (d / "AI Insider.md").write_text("# AI Insider\n", encoding="utf-8")
    assert c.post("/read/api/delete", json={"path": "信息跟进/简报/20261129_简报.md"}).status_code == 400
    assert c.post("/read/api/delete", json={"path": "信息跟进/AI Insider/AI Insider.md"}).status_code == 400
    assert (brief / "20261129_简报.md").exists() and (d / "AI Insider.md").exists()


def test_信息文章置顶和删图(vault, monkeypatch):
    d = _feed(vault, monkeypatch)
    c = _client()
    path = "信息跟进/AI Insider/20261129_A.md"
    assert c.post("/read/api/flag", json={"path": path, "key": "pinned", "on": True}).status_code == 200
    assert "\npinned: true\n" in (d / "20261129_A.md").read_text(encoding="utf-8")
    page = _get(c, "/read/f/" + path).get_data(as_text=True)
    mtime = re.search(r'data-mtime="([^"]+)"', page).group(1)
    r = c.post("/read/api/clip_image", json={"path": path, "src": "attachments/0123456789abcdef.jpg",
                                             "action": "remove", "mtime": mtime})
    assert r.status_code == 200 and "图二" not in r.json["html"]
    assert "第一段\n\n第二段\n" in (d / "20261129_A.md").read_text(encoding="utf-8")
    # 旧写法没有文件头：置顶加不了，文件不动
    before = (d / "20261128_B.md").read_text(encoding="utf-8")
    r = c.post("/read/api/flag", json={"path": "信息跟进/AI Insider/20261128_B.md", "key": "pinned", "on": True})
    assert r.status_code == 400 and (d / "20261128_B.md").read_text(encoding="utf-8") == before


def test_信息文章重下图片_下到订阅自己的_attachments(vault, monkeypatch):
    from core import clips as core_clips, sources
    d = _feed(vault, monkeypatch)
    remote = "https://img.example.com/p/1.png"
    src = core_clips.local_name(remote)
    f = d / "20261129_A.md"
    f.write_text(_FEED_CLIP.replace("![图二](attachments/0123456789abcdef.jpg)", f"![]({src})"), encoding="utf-8")
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: f'<p><img src="{remote}"></p>'.encode())
    got = {}

    def download(images, root=""):
        got.update(images)
        return len(images), 0
    monkeypatch.setattr(core_clips, "download_images", download)
    c = _client()
    path = "信息跟进/AI Insider/20261129_A.md"
    mtime = re.search(r'data-mtime="([^"]+)"', _get(c, "/read/f/" + path).get_data(as_text=True)).group(1)
    r = c.post("/read/api/clip_image", json={"path": path, "src": src, "action": "retry", "mtime": mtime})
    assert r.status_code == 200, r.json
    assert got == {f"Spark/信息跟进/AI Insider/{src}": remote}


# ---- 信息订阅文件夹的列表和剪藏是同一种列表（core/clips.load_clips、server._clips_page、_show_items）

_NEW_ART = ('---\ntitle: "新写法"\nsource: "Example Lab Blog"\nurl: "https://example.com/new"\nclipped: 2026-11-29\n'
            'published: 2026-11-20\ntags: ["模型", "安全"]\ntldr: "新写法的一句话"\n---\n\n# 新写法\n\n## 摘要\n\n新写法的一句话\n\n'
            '## 正文\n\n第一段\n\n[阅读原文](https://example.com/new)\n')
_OLD_ART = ("# 旧写法的标题\n\n- 来源：Example Lab Blog\n- 发布时间：2026年11月10日\n- 原文链接：https://example.com/old\n\n"
            "## 小结\n\n**旧写法的一句话**\n\n- 要点\n\n## 原文\n\n" + "This is a long English paragraph that was never translated at all. " * 5 + "\n")


def _blog(vault, monkeypatch, extra_rows=None):
    from core import settings as core_settings
    monkeypatch.setenv(core_settings.SETTINGS_ENV, str(vault / "settings" / "settings.json"))
    d = vault / "Spark" / "信息跟进" / "Example Lab Blog"
    d.mkdir(parents=True)
    (d / "20261120_new.md").write_text(_NEW_ART, encoding="utf-8")
    (d / "20261110_old.md").write_text(_OLD_ART, encoding="utf-8")
    (d / "Example Lab Blog.md").write_text("# Example Lab Blog\n\n总览\n", encoding="utf-8")
    (d / ".hidden.md").write_text("# x\n", encoding="utf-8")
    rows = {
        "n": {"entry": {"id": "n", "title": "新写法", "url": "https://example.com/new", "publish_date": "20261120"},
              "ok": True, "relative_path": "20261120_new.md", "summary": {"tldr": "缓存"}},
        "o": {"entry": {"id": "o", "title": "缓存标题", "url": "https://example.com/old", "publish_date": "20261110",
                        "publish_at": "2026-11-10T08:30:00+00:00", "captured_at": "2026-11-12T09:00:00+00:00"},
              "ok": True, "relative_path": "20261110_old.md", "summary": {"tldr": "缓存一句话", "tags": ["旧标签"]}},
        "gone": {"entry": {"id": "gone", "title": "删了"}, "ok": False, "no_content": True, "deleted": True,
                 "relative_path": None, "deleted_path": "20261101_gone.md"},
    }
    rows.update(extra_rows or {})
    (d / ".manifest.json").write_text(json.dumps({"entries": rows}), encoding="utf-8")
    return d


def test_load_clips_信息文件夹_旧写法用处理记录补_跳过总览和删掉的(vault, monkeypatch):
    d = _blog(vault, monkeypatch)
    (d / "20261101_gone.md").write_text(_OLD_ART, encoding="utf-8")
    got = {c["name"]: c for c in clips.load_clips(str(vault), "Spark/信息跟进/Example Lab Blog")}
    assert set(got) == {"20261120_new.md", "20261110_old.md"}   # 总览页、点开头的、标着删掉的都不列
    new, old = got["20261120_new.md"], got["20261110_old.md"]
    assert (new["title"], new["tags"], new["tldr"], new["published"]) == ("新写法", ["模型", "安全"], "新写法的一句话", "2026-11-20")
    # 旧写法：标题取文件里的 H1，一句话取「## 小结」那行，日期、时刻、标签取处理记录
    assert (old["title"], old["tldr"], old["tags"]) == ("旧写法的标题", "旧写法的一句话", ["旧标签"])
    assert (old["published"], old["clipped"], old["url"]) == ("2026-11-10", "2026-11-12", "https://example.com/old")
    assert old["published_at"].startswith("2026-11-10T") and old["clipped_at"].startswith("2026-11-12T")
    # 改了文件以后缓存跟着变
    (d / "20261110_old.md").write_text(_OLD_ART.replace("旧写法的一句话", "改过的一句话"), encoding="utf-8")
    again = {c["name"]: c for c in clips.load_clips(str(vault), "Spark/信息跟进/Example Lab Blog")}
    assert again["20261110_old.md"]["tldr"] == "改过的一句话"


def test_信息订阅的列表页和条目同剪藏(vault, monkeypatch):
    _blog(vault, monkeypatch)
    c = _client()
    page = _get(c, "/read/f/信息跟进/Example Lab Blog/").get_data(as_text=True)
    assert 'class="tagbar"' in page and "模型 1" in page and "新写法的一句话" in page and "旧写法的一句话" in page
    assert "订阅总览" in page and "共 2 篇" in page
    for gone in ("单集", "文字记录", "个议题", "期</span>"):
        assert gone not in page, gone
    # 点标签只看那一组
    only = _get(c, "/read/f/信息跟进/Example Lab Blog/?tag=模型").get_data(as_text=True)
    assert "新写法" in only and "缓存标题" not in only
    # 条目字段同剪藏
    items = _get(c, "/read/api/items?place=信息跟进/Example Lab Blog").json["items"]
    by = {i["id"]: i for i in items}
    assert set(by) == {"信息跟进/Example Lab Blog/20261120_new.md", "信息跟进/Example Lab Blog/20261110_old.md"}
    new = by["信息跟进/Example Lab Blog/20261120_new.md"]
    for key in ("tags", "published", "publishedAt", "clippedAt", "needs", "pinned", "stub", "snippet", "starred", "read", "show"):
        assert key in new, key
    assert (new["tags"], new["snippet"], new["origin"], new["saved"], new["show"]) == (
        ["模型", "安全"], "新写法的一句话", "https://example.com/new", False, "Example Lab Blog")
    old = by["信息跟进/Example Lab Blog/20261110_old.md"]
    # 标题按 core/catalog：处理记录里的 entry.title（文件里的 H1 不算）
    assert old["title"] == "缓存标题" and old["needs"] is True and old["clippedAt"].startswith("2026-11-12T")
    assert new["needs"] is False and "fill" not in new   # 有「## 摘要」、正文是中文：不缺
    # 缺的是哪样，Mac 菜单按它起名。旧写法（没有文件头、「## 小结」「## 原文」）没有摘要一节，只会缺译文
    assert old.get("legacy") is True and old["fill"] == "translate"
    # 存进剪藏的链接标 saved
    clip = vault / "Spark" / "剪藏"
    clip.mkdir()
    (clip / "20261129_c.md").write_text('---\ntitle: "c"\nurl: "https://example.com/new"\nclipped: 2026-11-29\n---\n\n# c\n\n## 正文\n\nx\n',
                                        encoding="utf-8")
    again = {i["id"]: i for i in _get(c, "/read/api/items?place=信息跟进/Example Lab Blog").json["items"]}
    assert again["信息跟进/Example Lab Blog/20261120_new.md"]["saved"] is True
    # 置顶写进文件头，条目里 pinned 跟上
    assert c.post("/read/api/flag", json={"path": "信息跟进/Example Lab Blog/20261120_new.md", "key": "pinned", "on": True}).status_code == 200
    third = {i["id"]: i for i in _get(c, "/read/api/items?place=信息跟进/Example Lab Blog").json["items"]}
    assert third["信息跟进/Example Lab Blog/20261120_new.md"]["pinned"] is True


def test_信息订阅夹着单集_文章走剪藏列表_单集照旧(vault, monkeypatch):
    d = _blog(vault, monkeypatch, {"ep": {
        "entry": {"id": "ep", "title": "第一期节目", "publish_date": "20261105"}, "ok": True,
        "relative_path": "transcripts/20261105_第一期节目.md", "speech_relative_path": "speech/20261105_第一期节目.md",
        "note_relative_path": "notes/20261105_第一期节目.md", "summary": {"tldr": "节目"}}})
    for sub in ("transcripts", "speech", "notes"):
        (d / sub).mkdir()
        (d / sub / "20261105_第一期节目.md").write_text("# 第一期节目\n\n正文\n", encoding="utf-8")
    c = _client()
    page = _get(c, "/read/f/信息跟进/Example Lab Blog/").get_data(as_text=True)
    assert 'class="tagbar"' in page and "共 2 篇" in page and "第一期节目" in page and "单集" in page
    items = _get(c, "/read/api/items?place=信息跟进/Example Lab Blog").json["items"]
    assert len(items) == 3
    ep = next(i for i in items if "第一期节目" in i["title"])
    assert [f["label"] for f in ep["files"]] == ["笔记", "整理稿", "文字记录"] and "tags" not in ep
    assert sum(1 for i in items if "tags" in i) == 2
    shows = {s["rel"]: s for s in _get(c, "/read/api/library").json["shows"]}
    assert shows["信息跟进/Example Lab Blog"]["count"] == "2 篇 · 1 期"


def test_信息订阅只有单集_仍是单集列表(vault, monkeypatch):
    from core import settings as core_settings
    monkeypatch.setenv(core_settings.SETTINGS_ENV, str(vault / "settings" / "settings.json"))
    d = vault / "Spark" / "信息跟进" / "某播客"
    for sub in ("transcripts", "notes"):
        (d / sub).mkdir(parents=True)
        (d / sub / "20261105_甲.md").write_text("# 甲\n\n正文\n", encoding="utf-8")
    (d / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {"e": {
        "entry": {"id": "e", "title": "甲", "publish_date": "20261105"}, "ok": True,
        "relative_path": "transcripts/20261105_甲.md", "note_relative_path": "notes/20261105_甲.md"}}}), encoding="utf-8")
    c = _client()
    page = _get(c, "/read/f/信息跟进/某播客/").get_data(as_text=True)
    assert "单集" in page and 'class="tagbar"' not in page and "订阅来的文章" not in page
    items = _get(c, "/read/api/items?place=信息跟进/某播客").json["items"]
    assert [i["title"] for i in items] == ["甲"] and "tags" not in items[0]
    assert {s["rel"]: s for s in _get(c, "/read/api/library").json["shows"]}["信息跟进/某播客"]["count"] == "1 期"


def test_信息订阅的数量写篇_不写单集和议题(vault, monkeypatch):
    _blog(vault, monkeypatch)
    shows = {s["rel"]: s for s in _get(_client(), "/read/api/library").json["shows"]}
    assert shows["信息跟进/Example Lab Blog"]["count"] == "2 篇"


def test_信息文章的日期是发布日_批量抓来的旧文章不排成今天(vault, monkeypatch):
    d = _blog(vault, monkeypatch)
    (d / "20200105_ancient.md").write_text(
        '---\ntitle: "很早的"\nclipped: 2026-11-30\npublished: 2020-01-05\ntldr: "x"\n---\n\n# 很早的\n\n## 摘要\n\nx\n\n## 正文\n\n正文\n',
        encoding="utf-8")
    c = _client()
    place = "/read/api/items?place=信息跟进/Example Lab Blog"
    default = _get(c, place).json["items"]
    assert [i["title"] for i in default] == ["新写法", "缓存标题", "很早的"]   # 默认按 core/catalog：条目按日期，散文档在后
    assert {i["title"]: i["date"] for i in default}["很早的"] == "2020-01-05"
    by_clip = _get(c, place + "&sort=clipped").json["items"]
    assert by_clip[0]["title"] == "很早的"   # 想按收录时间排也行
    # 「最新」页：旧文章还是按发布日，不会顶到最前
    latest = _get(c, "/read/api/items?place=latest").json["items"]
    ids = [i["id"] for i in latest if i["id"].startswith("信息跟进/")]
    assert ids[-1] == "信息跟进/Example Lab Blog/20200105_ancient.md"
    assert {i["id"]: i["date"] for i in latest}["信息跟进/Example Lab Blog/20200105_ancient.md"] == "2020-01-05"
    # 网页列表页的日期也是发布日
    page = _get(c, "/read/f/信息跟进/Example Lab Blog/").get_data(as_text=True)
    assert '<span class="date">2020-01-05</span>' in page


def test_旧写法信息文章标_legacy_有文件头的不标(vault, monkeypatch):
    _blog(vault, monkeypatch)
    by = {i["id"]: i for i in _get(_client(), "/read/api/items?place=信息跟进/Example Lab Blog").json["items"]}
    assert by["信息跟进/Example Lab Blog/20261110_old.md"]["legacy"] is True
    assert "legacy" not in by["信息跟进/Example Lab Blog/20261120_new.md"]


def test_详细摘要的四级标题照常显示_摘要和正文分开(vault):
    """重写成详细摘要（### 这篇在讲什么、### 关键数据和例子、#### 小标题）的剪藏：四级标题排成 <h4>，
    「#### 正文解读」这类带「正文」字样的小标题留在摘要里，不当正文的开头；正文照常是对照排版。"""
    from datetime import date
    from core import clip_compose as cc
    from tests.test_clip_compose import ARTICLE, DEEP_RAW
    s = cc.parse_summary(DEEP_RAW.replace("### 正文\n", ""), guide=True)
    body = "First paragraph in English here.\n\n> 第一段译文。\n\n## Section\n\nSecond paragraph in English.\n\n> 第二段译文。"
    text = cc.with_summary(cc.render(dict(ARTICLE, markdown=body), "", {"tldr": "旧", "tags": [], "body": "- 旧"}, date(2026, 11, 9)), s)
    d = vault / "Spark" / "剪藏"
    d.mkdir(parents=True, exist_ok=True)
    (d / "20261109_deep.md").write_text(text, encoding="utf-8")
    page = _get(_client(), "/read/f/剪藏/20261109_deep.md").get_data(as_text=True)
    a, b = page.index('<h2 id="摘要">摘要</h2>'), page.index('<h2 id="正文">正文</h2>')
    assert page.count('<h2 id="正文">') == 1 and a < b
    summary, rest = page[a:b], page[b:]
    for h in ('<h3 id="这篇在讲什么">这篇在讲什么</h3>', '<h3 id="关键数据和例子">关键数据和例子</h3>', ">正文解读：代理成为新用户</h4>", ">摘要之外的数据</h4>"):
        assert h in summary, h
    assert "<h4" not in rest and "GitHub 上 40% 的 PR 由代理起草" in summary
    assert rest.count('class="pair"') == 2 and "旧" not in summary
