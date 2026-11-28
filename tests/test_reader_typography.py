"""阅读页排版：正文语言判断（英文文档收紧行距）、对齐偏好、标题和配色对比度。"""

import os
import re
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark
from apps.reader import server as reader

ROOT = Path(__file__).resolve().parent.parent
EN = ("The quick brown fox jumps over the lazy dog while the market was closed for the holiday. " * 6)
ZH = "这是一段中文正文，用来测试语言判断，里面没有多少英文单词。" * 12


def _client():
    from werkzeug.test import Client
    return Client(spark.application)


def _get(c, path):
    return c.get(urllib.parse.quote(path, safe="/?=&"))


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    show = tmp_path / "Spark" / "Show"
    (show / "notes").mkdir(parents=True)
    (show / ".manifest.json").write_text("{}", encoding="utf-8")
    return show


# ---------------------------------------------------------------- body_language

def test_中文正文不是英文():
    assert reader.body_language(f"<p>{ZH}</p>") == ""


def test_英文正文是英文():
    assert reader.body_language(f"<h1>Title</h1><p>{EN}</p>") == "en"


def test_中英对照稿按中文排():
    # 每段英文后面跟一段中文译文：汉字占比远超 10%
    pair = f'<div class="pair"><div class="orig"><p>{EN[:300]}</p></div><div class="tr"><p>{ZH[:120]}</p></div></div>'
    assert reader.body_language(pair * 4) == ""


def test_太短不判():
    assert reader.body_language("<p>Hello world, this is short.</p>") == ""
    assert reader.body_language("") == ""


def test_代码_元信息_网址_读后感都不算():
    code = f"<pre><code>{'int main() { return 0; } ' * 40}</code></pre>"
    assert reader.body_language(code + f"<p>{ZH}</p>") == "", "代码再长也不算"
    assert reader.body_language(code) == "", "只有代码，拉丁字母不够"
    meta = f'<details class="docmeta"><summary>x</summary><dl>{EN}</dl></details><p>{ZH}</p>'
    assert reader.body_language(meta) == "", "元信息里的英文不算"
    urls = "<p>" + "https://example.com/some/very/long/path/to/page " * 20 + "</p>"
    assert reader.body_language(urls) == "", "网址不算"
    refl = f'<p>{EN}</p><section class="reflection"><h2>读后感</h2><div class="refl-body">{ZH * 3}</div></section>'
    assert reader.body_language(refl) == "en", "读者自己写的读后感不影响正文语言"


def test_汉字刚好够十分之一就按中文():
    latin = "a" * 900
    assert reader.body_language(f"<p>{latin}{'汉' * 100}</p>") == ""
    assert reader.body_language(f"<p>{latin}{'汉' * 99}</p>") == "en"


# ---------------------------------------------------------------- 页面

def test_英文文档的article带lang_en_中文没有(vault):
    (vault / "notes" / "en.md").write_text(f"# English\n\n{EN}\n", encoding="utf-8")
    (vault / "notes" / "zh.md").write_text(f"# 中文\n\n{ZH}\n", encoding="utf-8")
    c = _client()
    en = _get(c, "/read/f/Show/notes/en.md").get_data(as_text=True)
    zh = _get(c, "/read/f/Show/notes/zh.md").get_data(as_text=True)
    assert '<article class="doc" lang="en" data-path=' in en
    assert '<html lang="zh-CN" class="reader">' in en, "页面语言不变"
    assert '<article class="doc" data-path=' in zh and 'lang="en"' not in zh.split("<main")[1]


def test_frontmatter里的英文不让中文文档变英文(vault):
    meta = "---\n" + "".join(f"key{i}: {EN[:80]}\n" for i in range(10)) + "---\n\n"
    (vault / "notes" / "m.md").write_text(meta + f"# 中文\n\n{ZH}\n", encoding="utf-8")
    page = _get(_client(), "/read/f/Show/notes/m.md").get_data(as_text=True)
    assert 'lang="en"' not in page.split("<main")[1]


# ---------------------------------------------------------------- 偏好和样式

def test_对齐偏好在面板和脚本里(vault):
    (vault / "notes" / "a.md").write_text("# A\n\n正文\n", encoding="utf-8")
    page = _get(_client(), "/read/f/Show/notes/a.md").get_data(as_text=True)
    assert 'data-align="left"' in page and 'data-align="justify"' in page
    assert "左对齐" in page and "两端对齐" in page
    js = (ROOT / "static" / "common" / "read-prefs.js").read_text(encoding="utf-8")
    assert "ALIGNS" in js and "align: 'left'" in js, "默认左对齐"
    assert "el.dataset.align" in js
    rjs = (ROOT / "apps" / "reader" / "static" / "reader.js").read_text(encoding="utf-8")
    assert rjs.count("'align'") == 2
    css = (ROOT / "apps" / "reader" / "static" / "reader.css").read_text(encoding="utf-8")
    assert 'html.reader[data-align="justify"] article.doc :is(p, li)' in css
    # 两端对齐不碰标题、表格、代码
    assert "text-align: justify" not in css.replace('data-align="justify"', "").split("{")[0]
    assert re.search(r'\[data-align="justify"\][^{]*\{ hyphens: auto', css)


def test_中档栏宽是700():
    js = (ROOT / "static" / "common" / "read-prefs.js").read_text(encoding="utf-8")
    css = (ROOT / "static" / "common" / "read-prefs.css").read_text(encoding="utf-8")
    assert "['narrow', '窄', 620], ['normal', '中', 700], ['wide', '宽', 920]" in js
    assert "--measure: 700px" in css and '[data-width="narrow"] { --measure: 620px' in css


def test_标题字重字号和英文行距():
    css = (ROOT / "apps" / "reader" / "static" / "reader.css").read_text(encoding="utf-8")
    assert "h1, h2, h3, h4, h5, h6 { font-weight: 600; line-height: 1.25; margin: 1.4em 0 .6em;" in css
    for sel, size in (("h1", "2em"), ("h2", "1.47em"), ("h3", "1.2em"), ("h4", "1.08em")):
        assert re.search(r"^%s \{ font-size: %s;" % (sel, re.escape(size)), css, re.M), sel
    assert "h4 { font-size: 1.08em; color: var(--ink-2); }" in css
    assert "h5, h6 { font-size: 1em; color: var(--ink-2); }" in css
    assert 'article.doc[lang="en"] { line-height: calc(var(--lh, 1.75) * .86); }' in css
    assert "text-autospace: normal" in css and "line-break: strict" in css and "text-wrap: balance" in css
    assert "font-variant-numeric: tabular-nums" in css.split("table {")[1].split("}")[0]


# ---------------------------------------------------------------- 配色对比度

def _lum(hex_):
    def lin(c):
        c /= 255
        return c / 12.92 if c <= .03928 else ((c + .055) / 1.055) ** 2.4
    r, g, b = (int(hex_[i:i + 2], 16) for i in (1, 3, 5))
    return .2126 * lin(r) + .7152 * lin(g) + .0722 * lin(b)


def _ratio(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + .05) / (lo + .05)


def _themes():
    css = (ROOT / "static" / "common" / "read-prefs.css").read_text(encoding="utf-8")
    out = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*--ink-2[^{}]*)\}", css):
        vals = dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6})", body))
        m = re.search(r'html\.reader\[data-theme="(kami|white|sepia|gray|night)"\]', sel)
        out[m.group(1) if m else "auto-dark"] = vals
    return out


def test_次要墨色在各主题的三种底色上都过4点5():
    themes = _themes()
    assert {"kami", "white", "sepia", "gray", "night", "auto-dark"} <= set(themes), themes.keys()
    for name, v in themes.items():
        for bg in ("paper", "paper-2", "chip"):
            assert _ratio(v["ink-2"], v[bg]) >= 4.5, (name, bg, _ratio(v["ink-2"], v[bg]))
        assert _ratio(v["accent"], v["paper"]) >= 4.5, name


def test_羊皮纸强调色和手机一致():
    css = (ROOT / "static" / "common" / "read-prefs.css").read_text(encoding="utf-8")
    assert "--accent: #1e4a8c" in css and "#1b365d" not in css
