"""
Spark 阅读：在浏览器里直接读笔记库 Spark/ 目录下生成的 Markdown。

平时由 spark.py 挂在 /read 下。页面在服务端渲染好（mistune）。整理稿里「原文段落 +
中文引用块」的对照结构，宽屏下排成左右两栏。

页面先给标题和摘要：开头的元信息（frontmatter、「- 所属节目：…」那串）折成一行，点开才看全。
标题够多的长文带目录（宽屏左侧跟着滚，窄屏正文上面折起来），每个标题有固定的锚点。
节目 / 会议文件夹页先列单集：每期一行，可读标题、日期，后面是笔记 / 整理稿 / 文字记录的入口。

排版像 Safari 阅读模式那样可以现场切换：顶栏「Aa」里选配色、字体、字号和栏宽，
全靠 CSS 变量，选择存在浏览器本地（static/theme.js 在首屏前套上，避免闪一下）。
读写偏好的脚本和配色 / 字体栈 CSS 放在根目录 static/common/read-prefs.*，跟设置页 /settings
的「阅读体验」共用同一份 localStorage；「Aa」只放常用的三种字体，更多字体在设置页选。

读的时候选中文字可以「高亮」或「摘录」：
- 高亮直接写回原文件，用 Obsidian 自己的 ==文字== 语法，两边看到的一样；是某一期的
  整理稿或文字记录的话，再在这一期 notes/ 里的小结末尾「我的高亮」记一条。小结、整理稿、
  专题整篇重新生成时，划线、批注、读后感由 core.annotations.carry_over 接回新内容；
- 摘录追加到 Spark/摘录.md（新的在上面），带出处链接和可选的想法，同时把这段高亮。
写之前核对页面打开时文件的修改时间，文件在别处（比如 Obsidian）改过就拒绝，免得覆盖。

笔记洞察的报告和演示也在这里读。老布局（库根目录 output/）地址是 /read/r/…，内部路径写成 "@r/…"；
新布局（Spark/报告/，core/output_layout 现查）报告在 Spark/ 里面，地址是 /read/f/报告/…，老的 /read/r/… 按别名表跳过去：
- 报告就是 Markdown，跟别的页面一样能换排版、高亮、摘录，高亮汇总在报告自己末尾的「我的高亮」；
- 演示（.deck.html）原样打开，再注入一段标注脚本：在幻灯片上高亮的句子记进对应报告的
  「我的高亮」（带「演示第 N 页」），打开演示时读回来标上。演示文件本身不改，重新生成也不丢。
  演示的配图在旁边的 x.deck.assets/ 里，/read/r/x.deck.assets/slide-N.png 只给这种文件夹里的图片。

设置页「阅读体验」可以导入 Typora / Obsidian 主题 CSS（themes.py 清洗成只作用于正文的样式）：
/read/api/themes 导入 / 列出，DELETE /read/api/themes/<id> 删除，产物以同源样式表
/read/themes/<id>.css 提供，所以 CSP 不用放松。用哪个主题是浏览器本地的阅读偏好，theme.js 首屏前挂上。
"""

from __future__ import annotations

import html
import ipaddress
import json
import secrets
import os
import re
import threading
import time
import unicodedata
import urllib.parse
from datetime import datetime

import mistune
from flask import Flask, abort, jsonify, redirect, request, send_file, send_from_directory
from mistune.renderers.html import HTMLRenderer

from apps.read import themes as reader_themes
from core import annotations as core_notes
from core import atomic
from core import catalog as core_catalog
from core import clip_capture
from core import clip_compose
from core import clip_video
from core import papers as core_papers
from core import related as core_related
from core import related_store as core_related_store
from core import paper_read as core_paper_read
from core import remote_tasks
from core import search_index as core_search
from core import clips as core_clips
from core import doctime
from core import feed_ledger as core_feed_ledger
from core import jottings as core_jottings
from core import layout as core_layout
from core import manifest as core_manifest
from core import remarks as core_remarks
from core import summit_dates
from core import tags as core_tags
from core import track_translate as core_track
from core import readlog as core_readlog
from core import output_layout
from core import vault as core_vault
from core import vault_moves
from core import web_guard

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
EXCERPTS_NAME = "摘录.md"
MAX_SELECTION_CHARS = 4000

app = Flask(__name__, static_folder=None)


def _csp_for_path(path: str):
    # 演示是笔记洞察自己生成的单文件 HTML，翻页靠它内嵌的脚本，只有这一种页面放开内联脚本
    if path.endswith(".deck.html"):
        return {"script-src": "'self' 'unsafe-inline'"}
    # 论文的 PDF 原件是阅读页自己用 iframe 嵌进来的，只有它允许被同源页面嵌入
    if path == "/api/paper_pdf":
        return {"frame-ancestors": "'self'"}
    # 云端文章（Mac 的 WKWebView 显示，内容不可信）：图片只认 Mac 端的 spark-cloud-img: 协议和本站样式资源，
    # 不许内联脚本（script-src 'self' 是默认）、不许嵌框架、不许发请求
    if path == "/api/cloud/render":
        return {"img-src": "spark-cloud-img: 'self'", "frame-src": "'none'", "connect-src": "'none'",
                "form-action": "'none'"}
    return None


_APP_CSP = {"img-src": "'self' data: https:"}
web_guard.install(app, csp=_APP_CSP, csp_for_path=_csp_for_path)


def _root() -> str:
    return core_vault.spark_dir()


# ---------------------------------------------------------------- 路径

REPORTS = "@r"   # 内部路径里笔记洞察报告目录的前缀


def _reports_root() -> str:
    return core_vault.reports_dir()


def _source_copies(folder: str) -> int:
    """报告文件夹里来源材料副本的篇数（新布局，不进列表、不进检索，篇数里也不算）。"""
    n = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        n += sum(1 for f in filenames if f.endswith(".md") and not f.startswith(".")
                 and core_search.is_source_copy(_vault_rel(os.path.join(dirpath, f))))
    return n


def _new_layout() -> bool:
    """新布局：报告在 Spark/报告/，在 Spark/ 里面，用 /f/报告/… 读，不再有 /r/ 这个第二个根。每次现查。"""
    return output_layout.is_new_layout(core_vault.vault_root())


def _resolve(rel: str) -> str | None:
    """rel 是相对 Spark/ 的路径，或 "@r/…" 相对报告目录。点开头的（.cache、.manifest.json）
    一律不给看，也不许 .. 跳出去。"""
    rel = rel.strip("/")
    parts = [p for p in rel.split("/") if p]
    base = _root()
    if parts and parts[0] == REPORTS:
        base, parts = _reports_root(), parts[1:]
    if any(p.startswith(".") for p in parts):
        return None
    if base == _root() and parts and core_layout.is_vault_rel(parts[0]):
        return None   # 保险箱（Spark/保险箱/）不走普通的阅读、高亮、删除，只走 /vault/ 和 /api/vault/
    root = os.path.realpath(base)
    try:
        path = os.path.realpath(os.path.join(root, *parts))
    except ValueError:   # 路径里带 %00 这类空字节
        return None
    if path != root and not path.startswith(root + os.sep):
        return None
    return path


def _in(path: str, base: str) -> bool:
    base = os.path.realpath(base)
    return path == base or path.startswith(base + os.sep)


def _rel(path: str) -> str:
    real = os.path.realpath(path)
    if _in(real, _reports_root()) and not _in(real, _root()):
        tail = os.path.relpath(real, os.path.realpath(_reports_root())).replace(os.sep, "/")
        return REPORTS if tail == "." else f"{REPORTS}/{tail}"
    return os.path.relpath(real, os.path.realpath(_root())).replace(os.sep, "/")


def _url(rel: str, *, is_dir: bool = False) -> str:
    rel = rel.strip("/")
    sr = request.script_root
    if rel == REPORTS or rel.startswith(REPORTS + "/"):
        tail = rel[len(REPORTS):].strip("/")
        if _new_layout():   # 内部的 "@r/…" 在新布局里就是 报告/…
            return _url(f"{output_layout.REPORTS_DIR}/{tail}".strip("/"), is_dir=is_dir)
        return f"{sr}/r/{urllib.parse.quote(tail)}" + ("/" if is_dir and tail else "")
    tail = urllib.parse.quote(rel) + ("/" if is_dir and rel else "")
    return f"{sr}/f/{tail}" if rel else f"{sr}/"


def _link(path: str) -> str:
    """指向某个 .md 的站内链接。节目 / 会议主页（X/X.md）指到文件夹页，那里排的就是主页。"""
    d = os.path.dirname(path)
    if os.path.basename(path) == os.path.basename(d) + ".md":
        return _url(_rel(d), is_dir=True)
    return _url(_rel(path))



# ---------------------------------------------------------------- Markdown

class _Renderer(HTMLRenderer):
    def link(self, text, url, title=None):
        out = super().link(text, url, title)
        if re.match(r"(?i)https?://", url):
            out = out.replace("<a ", '<a target="_blank" rel="noopener" ', 1)
        return out


def _mark_plugin(md) -> None:
    """==划线==：按 core/annotations.MARK_PATTERN 认（不用 mistune 自带的 mark，它的口径和手机、划线统计不一样）。"""
    def parse(inline, m, state):
        new_state = state.copy()
        new_state.src = m.group("spark_mark")
        state.append_token({"type": "mark", "children": inline.render(new_state)})
        return m.end()

    md.inline.register("mark", core_notes.MARK_PATTERN.replace("==(", "==(?P<spark_mark>", 1), parse, before="link")
    md.renderer.register("mark", lambda _r, text: f"<mark>{text}</mark>")


_md = mistune.create_markdown(renderer=_Renderer(escape=True),
                              plugins=["table", "strikethrough", "url", _mark_plugin])

# ---- 公式：$…$ 和 $$…$$ 先换成占位符，免得下标的 _ 被当成斜体；渲染完再换回来，浏览器里由 KaTeX 排版。
# 文字稿里美元金额很多（「$5-$10」「$100BN … $」），行内公式只认像公式的：
# 开头 $ 前面不是字母数字，后面不是空格；结尾 $ 前面不是空格，后面不是字母数字；
# 内容不跨行、没有汉字，且带 \ ^ _ = { 之一，或者是 n、(k, v) 这种很短的变量写法。代码里的不动。
_CODE_OR_MATH_RE = re.compile(
    r"(?P<code>^```.*?^```[ \t]*$|`[^`\n]+`)"
    r"|\$\$(?P<block>[^$]+?)\$\$"
    r"|(?<![\w.$\\])\$(?P<inline>[^\s$](?:[^$\n]{0,298}[^\s$\\])?)\$(?![\w$])",
    re.S | re.M)
_MATHY_RE = re.compile(r"[\\^_={]")
_SHORT_VAR_RE = re.compile(r"[A-Za-z0-9 ,+\-*/<>()|.']{1,10}")
# 占位符带一段每个进程随机的前缀：正文（尤其是云端不可信的正文）里手写的「SPARKMATH0X」认不成占位符，
# 不会被换成标签、也不会因编号越界抛异常。每次渲染换前缀要改 _take_math / _put_math 的签名，用进程级随机已够（正文看不到它）。
_PH = secrets.token_hex(8)
_MATH_KEY_RE = re.compile(rf"SPARKMATH{_PH}_(\d+)X")


def _looks_math(tex: str) -> bool:
    if re.search(r"[一-鿿]", tex):
        return False
    if _MATHY_RE.search(tex):
        return True
    return bool(_SHORT_VAR_RE.fullmatch(tex)) and not re.search(r"[A-Za-z]{3}", tex)


def _take_math(body: str) -> tuple[str, list[tuple[bool, str]]]:
    maths: list[tuple[bool, str]] = []

    def alone(m) -> bool:
        s = m.string
        start = s.rfind("\n", 0, m.start()) + 1
        end = s.find("\n", m.end())
        return not s[start:m.start()].strip() and not s[m.end():end if end >= 0 else len(s)].strip()

    def sub(m):
        if m.group("code"):
            return m.group(0)
        block = m.group("block")
        tex = block if block is not None else m.group("inline")
        if not tex.strip() or "\n\n" in tex or (block is None and not _looks_math(tex)):
            return m.group(0)
        maths.append((block is not None, tex.strip()))
        key = f"SPARKMATH{_PH}_{len(maths) - 1}X"
        # 单独成行的 $$…$$ 自成一段
        return f"\n\n{key}\n\n" if block is not None and alone(m) else key

    return _CODE_OR_MATH_RE.sub(sub, body), maths


def _put_math(out: str, maths: list[tuple[bool, str]]) -> str:
    if not maths:
        return out

    def sub(m):
        i = int(m.group(1))
        if i >= len(maths):   # 对不上的编号：原样留着
            return m.group(0)
        display, tex = maths[i]
        if display:
            return f'<div class="math">$${html.escape(tex)}$$</div>'
        return f'<span class="math">\\({html.escape(tex)}\\)</span>'

    # 自成一段的公式块不要再套一层 <p>
    out = re.sub(rf"<p>(SPARKMATH{_PH}_\d+X)</p>", lambda m: m.group(1), out)
    return _MATH_KEY_RE.sub(sub, out)


_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_WIKILINK_RE = re.compile(r"\[\[((?:(?!\[\[)[^\]|#])+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]")
# 整理稿的双语结构：原文一段（或标题），紧跟一个只装译文的引用块
_PAIR_RE = re.compile(
    r"(<(p|h[1-6])>(?:(?!</\2>).)*</\2>)\n<blockquote>\n((?:(?!</?blockquote>).)*)</blockquote>", re.S)


def _split_frontmatter(text: str) -> tuple[list[tuple[str, object]], str]:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return [], text
    items = []
    for line in m.group(1).splitlines():
        key, sep, val = line.partition(":")
        if not sep or not key.strip():
            continue
        val = val.strip()
        if val.startswith(("[", '"')):
            try:
                val = json.loads(val)
            except ValueError:
                pass
        items.append((key.strip(), val))
    return items, text[m.end():]


def _wikilink_target(name: str, here_dir: str) -> str | None:
    name = name.strip()
    root = os.path.realpath(_root())
    if "/" in name:
        # 带路径的写法（摘录里的出处就是这样写的）：从库根目录或 Spark/ 算起
        for base in (core_vault.vault_root(), root):
            cand = os.path.realpath(os.path.join(base, name + ".md"))
            if cand.startswith(root + os.sep) and os.path.isfile(cand):
                return cand
    d = here_dir
    while True:
        cand = os.path.join(d, name + ".md")
        if os.path.isfile(cand):
            return cand
        if d == root or not d.startswith(root):
            break
        d = os.path.dirname(d)
    cand = os.path.join(root, name, name + ".md")
    if os.path.isfile(cand):
        return cand
    show = core_layout.resolve_show(root, name)   # 新布局：会议/X、播客/X
    cand = os.path.join(root, *show.split("/"), name + ".md") if show else ""
    return cand if cand and os.path.isfile(cand) else None


def _wikilink_html(m: re.Match, here_dir: str | None) -> str:
    label = html.escape((m.group(2) or m.group(1)).strip())
    if here_dir is None:   # 云端文章：不查本机笔记库，一律纯文字
        return label
    target = _wikilink_target(m.group(1), here_dir)
    if not target:
        return label
    return f'<a href="{html.escape(_link(target))}">{label}</a>'


def _inline(value: object, here_dir: str | None) -> str:
    if isinstance(value, list):
        return "".join(f'<span class="chip">{_inline(v, here_dir)}</span>' for v in value)
    text = str(value)
    if re.match(r"https?://", text) and not (here_dir is None and _cloud_local_host(text)):   # 云端文章：本机地址不做链接
        e = html.escape(text)
        return f'<a href="{e}" target="_blank" rel="noopener">{e}</a>'
    out, pos = [], 0
    for m in _WIKILINK_RE.finditer(text):
        out.append(html.escape(text[pos:m.start()]))
        out.append(_wikilink_html(m, here_dir))
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


# ---- 批注：Obsidian 脚注「==划的字==[^note-3]」，文末「[^note-3]: 批注」（同手机 DocEdit 的批注）。
# 页面上脚注号换成一个不带字的小气泡（选字、找原文都不受影响），文末那几行不显示，点气泡看、改、删。
_NOTE_DEF_RE = re.compile(r"^\[\^note-(\d+)\]:[ \t]?(.*)$", re.M)
_NOTE_REF_RE = re.compile(r"\[\^note-(\d+)\](?!:)")
_NOTE_KEY_RE = re.compile(rf"SPARKNOTE{_PH}_(\d+)X")


def _note_defs(text: str) -> dict[int, str]:
    return {int(m.group(1)): m.group(2) for m in _NOTE_DEF_RE.finditer(text)}


def _take_notes(body: str) -> tuple[str, dict[int, str]]:
    if "[^note-" not in body:
        return body, {}
    notes = _note_defs(body)
    body = re.sub(r"^\[\^note-\d+\]:.*\n?", "", body, flags=re.M)
    return _NOTE_REF_RE.sub(lambda m: f"SPARKNOTE{_PH}_{m.group(1)}X" if int(m.group(1)) in notes else "", body), notes


def _put_notes(out: str, notes: dict[int, str]) -> str:
    if not notes:
        return out

    def bubble(m: re.Match) -> str:
        nid = int(m.group(1))
        if nid not in notes:
            return m.group(0)
        return (f'<button type="button" class="note-ref" data-note="{nid}" data-text="{html.escape(notes[nid])}" '
                f'aria-label="批注：{html.escape(notes[nid])}" title="{html.escape(notes[nid])}"></button>')
    return _NOTE_KEY_RE.sub(bubble, out)


def render_markdown(text: str, here_dir: str, *, bilingual: bool = False, date_hint: str = "") -> tuple[str, str]:
    """返回 (标题, 正文 HTML)。"""
    title, out, _heads = _render(text, here_dir, bilingual=bilingual, date_hint=date_hint)
    return title, out


def _render(text: str, here_dir: str | None, *, bilingual: bool | None = False,
            date_hint: str = "", md=None) -> tuple[str, str, list[dict]]:
    """返回 (标题, 正文 HTML, 标题列表)。标题都带上锚点；开头的元信息收进一个默认折起的 <details>。
    只改排版不动文字：高亮是拿选中的文字回源码里找的，页面上的字要和源码对得上。
    here_dir=None（云端文章）：不查笔记库，[[wikilink]] 一律纯文字。md：换用别的 Markdown 解析器（云端用更严的）。"""
    text = text.replace(_PH, "")   # 占位符的随机前缀万一被正文拿到，也不能让正文造出占位符
    meta, body = _split_frontmatter(text)

    def wl(m):
        target = _wikilink_target(m.group(1), here_dir) if here_dir is not None else None
        label = (m.group(2) or m.group(1)).strip()
        return f"[{label}](<{_link(target)}>)" if target else label

    body, notes = _take_notes(body)
    body = _WIKILINK_RE.sub(wl, body)
    title_m = re.search(r"^# (.+)$", body, re.M)
    title = title_m.group(1).strip() if title_m else ""
    body, maths = _take_math(body)
    out = _put_notes(_put_math((md or _md)(body), maths), notes)
    if bilingual is None:
        bilingual = _looks_bilingual(out)
    if bilingual:
        def pair_up(part: str) -> str:
            part = _PAIR_RE.sub(r'<div class="pair"><div class="orig">\1</div><div class="tr">\3</div></div>', part)
            part = _LIST_PAIR_RE.sub(r'<div class="pair pair-item"><div class="orig">\1</div><div class="tr">\3</div></div>', part)
            return _QUOTE_PAIR_RE.sub(_quote_pair, part)
        # 信息文章只有「## 原文」一节是原文加译文；小结里一句话后面跟的引用不是译文，不排成对照
        m = _ORIGINAL_SECTION_RE.search(out)
        out = out[:m.start(1)] + pair_up(m.group(1)) + out[m.end(1):] if m else pair_up(out)
    out = _TABLE_RE.sub(_tidy_table, out)
    out, heads = _anchor_headings(out)
    out = _fold_meta(out, meta, here_dir, date_hint)
    return title, out, heads


_BLOCKQUOTE_RE = re.compile(r"<blockquote>.*?</blockquote>", re.S)
# 英文原文本身是引用、后面跟着带汉字的引用（剪藏逐段翻译）：也是一对，两边都按引用排
_QUOTE_PAIR_RE = re.compile(r"(<blockquote>\n((?:(?!</?blockquote>).)*)</blockquote>)\n(<blockquote>\n((?:(?!</?blockquote>).)*)</blockquote>)", re.S)
# 原文是一条列表项（「01. xxx」逐条翻译时每条单独成一个列表），后面跟着装列表的引用（译文）：也是一对。
# 不配的话每条都是一个列表加一个引用，行距很大、左边的竖线一段一段断开。只认一层的列表（里面没有嵌套列表）
_LIST_PAIR_RE = re.compile(
    r"(<(ol|ul)(?: [^>]*)?>(?:(?!</?(?:ol|ul)[ >]).)*</\2>)\n<blockquote>\n"
    r"(<(?:ol|ul)(?: [^>]*)?>(?:(?!</?(?:ol|ul)[ >]|</?blockquote>).)*</(?:ol|ul)>\n)</blockquote>", re.S)
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")


def _quote_pair(m: re.Match) -> str:
    if _HAN_RE.search(m.group(4)) and not _HAN_RE.search(m.group(2)):
        return f'<div class="pair"><div class="orig">{m.group(1)}</div><div class="tr">{m.group(3)}</div></div>'
    return m.group(0)


def _looks_bilingual(html_out: str) -> bool:
    """剪藏译好的英文文章（每段原文后面跟一段「> 译文」）才按中英对照排；
    同手机 Markdown.isBilingual：至少 3 段配成对，并且占了正文段落的三成以上；
    或者是只有一两段的短文章（短新闻），但每一段外文后面都跟着中文译文（_all_paired）。"""
    pairs = len(_PAIR_RE.findall(html_out)) + len(re.findall(r"</(?:ul|ol)>\n<blockquote>", html_out)) \
        + sum(1 for m in _QUOTE_PAIR_RE.finditer(html_out) if _quote_pair(m) != m.group(0))
    paras = _BLOCKQUOTE_RE.sub("", html_out).count("<p>")
    return (pairs >= 3 and pairs >= paras * 0.3) or _all_paired(html_out)


_ORIGINAL_SECTION_RE = re.compile(r"<h2>原文</h2>(.*?)(?=<h2>|\Z)", re.S)   # 信息文章的「## 原文」一节


_CLIP_BODY_HEAD = "<h2>正文</h2>"
_CLIP_LINK_RE = re.compile(r"<p><a [^>]*>阅读原文</a></p>")


def _clip_body_html(html_out: str) -> str:
    """剪藏写法的文章（剪藏、论文、信息文章同一种）：「## 正文」后面到文末「阅读原文」链接之前。
    没有「## 正文」的文档返回整篇。"""
    i = html_out.find(_CLIP_BODY_HEAD)
    if i < 0:
        return html_out
    part = html_out[i + len(_CLIP_BODY_HEAD):]
    links = list(_CLIP_LINK_RE.finditer(part))
    return part[:links[-1].start()] if links else part


def _mostly_han(s: str) -> bool:
    return len(_HAN_RE.findall(s)) * 5 > len(s)


def _all_paired(html_out: str) -> bool:
    """短文章：每一段外文后面都跟着中文译文。旧写法的信息文章只看「## 原文」一节，
    剪藏写法的文章只看「## 正文」一节（摘要不是原文），别的文档看整篇。"""
    m = _ORIGINAL_SECTION_RE.search(html_out)
    part = m.group(1) if m else _clip_body_html(html_out)
    paras = _BLOCKQUOTE_RE.sub("", part).count("<p>")
    found = [x for x in _PAIR_RE.finditer(part) if x.group(2) == "p"]
    return paras >= 1 and len(found) == paras and all(
        _HAN_RE.search(x.group(3)) and not _mostly_han(_TAG_RE.sub("", x.group(1))) for x in found)


# ---- 表格：整列都是「尚无定论」这种几个字的短词时不折行，免得被长列挤成一字一行。
# 不折行的列总宽要有上限，太多了长列反而没地方；放不下时先留最窄的。
# 三列以上、有数据行的表在手机上一行排成一张卡片，每格前面带上表头

_TABLE_RE = re.compile(r"<table>.*?</table>", re.S)
_ROW_RE = re.compile(r"<tr>.*?</tr>", re.S)
_CELL_RE = re.compile(r"<(t[hd])([^>]*)>(.*?)</\1>", re.S)
_SHORT_CELL = 8     # 一个汉字算 1，英文数字算 0.5
_SHORT_TOTAL = 24   # 不折行的列加起来的上限，约占默认栏宽的六成
_CELL_PADDING = 1.5


def _cell_text(inner: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()


def _text_width(s: str) -> float:
    return sum(1 if ord(c) > 0x2e7f else 0.5 for c in s)


def _short_columns(width: dict[int, float]) -> set[int]:
    short = {i for i, w in width.items() if w <= _SHORT_CELL}
    if len(short) == len(width):
        return set()
    kept, total = set(), 0.0
    for i in sorted(short, key=lambda k: width[k]):
        total += width[i] + _CELL_PADDING
        if total > _SHORT_TOTAL:
            break
        kept.add(i)
    return kept


def _tidy_table(m: re.Match) -> str:
    table = m.group(0)
    rows = [_CELL_RE.findall(r) for r in _ROW_RE.findall(table)]
    head = [_cell_text(inner) for tag, _, inner in rows[0]] if rows and rows[0][0][0] == "th" else []
    width: dict[int, float] = {}
    for cells in rows:
        for i, (_, _, inner) in enumerate(cells):
            width[i] = max(width.get(i, 0), _text_width(_cell_text(inner)))
    short = _short_columns(width)

    def row(rm: re.Match) -> str:
        i = -1

        def cell(c: re.Match) -> str:
            nonlocal i
            i += 1
            attrs = c.group(2) + (' class="nw"' if i in short else "")
            if c.group(1) == "td" and 0 < i < len(head) and head[i]:
                attrs += f' data-label="{html.escape(head[i])}"'
            return f"<{c.group(1)}{attrs}>{c.group(3)}</{c.group(1)}>"
        return _CELL_RE.sub(cell, rm.group(0))
    table = _ROW_RE.sub(row, table)
    return table.replace("<table>", '<table class="stack">', 1) if len(width) >= 3 and len(rows) > 1 else table


# ---- 元信息：frontmatter 和标题下面「- 所属节目：…」这种键值列表，默认折起来

# 标题、一句话摘要（报告是副标题 + 摘要）之后紧跟的键值列表才算元信息。
# 副标题只在后面跟着摘要时才认，免得把「# 标题」下面直接的「## 要点」当成副标题
_META_HEAD_RE = re.compile(
    r"\A(\s*<h1[^>]*>(?:(?!</h1>).)*</h1>\n"
    r"(?:(?:<h[23][^>]*>(?:(?!</h[23]>).)*</h[23]>\n)?<blockquote>\n(?:(?!</?blockquote>).)*</blockquote>\n)?)"
    r"(<ul>\n(?:<li>[^<：\n]{1,16}：(?:(?!</li>).)*</li>\n){2,}</ul>\n)?", re.S)
_LI_RE = re.compile(r"<li>((?:(?!</li>).)*)</li>", re.S)


def _plain(value: object) -> str:
    if isinstance(value, list):
        return "、".join(_plain(v) for v in value)
    return _WIKILINK_RE.sub(lambda m: (m.group(2) or m.group(1)).strip(), str(value)).strip()


def _meta_label(fields: dict[str, str], date_hint: str) -> str:
    """折起来时显示的一行：节目 · 日期 · 时长（报告是 类型 · 日期 · 篇数），有哪个写哪个。"""
    def first(*keys):
        return next((fields[k] for k in keys if fields.get(k)), "")
    date = first("发布时间", "发表时间", "播出时间", "播出", "date", "日期") or date_hint
    when = doctime.parse(date)
    if when is not None:   # 新写法「2026年11月19日，21:12（UTC+8）」折起来只显示哪天
        date = doctime.day(when).isoformat()
    parts = [first("所属节目", "所属会议", "节目"), first("type"), date, first("时长"), first("sources")]
    return " · ".join(p for p in parts if p) or "文档信息"


def _fold_meta(out: str, meta: list[tuple[str, object]], here_dir: str | None, date_hint: str) -> str:
    m = _META_HEAD_RE.match(out)
    items = m.group(2) if m else None
    if not meta and not items:
        return out
    fields = {k: _plain(v) for k, v in meta}
    for li in _LI_RE.findall(items or ""):
        k, _, v = _heading_text(li).partition("：")
        fields.setdefault(k.strip(), v.strip())
    inner = ""
    if meta:
        rows = "".join(f"<dt>{html.escape(k)}</dt><dd>{_inline(v, here_dir)}</dd>" for k, v in meta)
        inner += f'<dl class="meta">{rows}</dl>'
    if items:
        inner += items.replace("<ul>", '<ul class="meta-list">', 1)
    block = (f'<details class="docmeta"><summary>{html.escape(_meta_label(fields, date_hint))}</summary>'
             f"{inner}</details>\n")
    if not m:   # 开头没有标题：放最前面
        return block + out
    return out[:m.end(1)] + block + out[m.end():]


# ---- 标题锚点和目录

# 页面上别的元素已经占用的 id，标题不能重名
_RESERVED_IDS = {"aa", "prefs", "size-now", "toc", "episodes", "main", "top",
                 "custom-theme", "ct-name", "ct-off"}
_HEADING_SCAN_RE = re.compile(r'<blockquote>|</blockquote>|<div class="tr">|</div>|<h([1-6])>(.*?)</h\1>', re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_ORIG_OPEN = '<div class="orig">'


def _heading_text(inner: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub("", inner)).split())


def _slug(text: str) -> str:
    """标题文字 → 锚点：留中文、字母、数字，空白换成 -，标点去掉。同一个标题每次得到同一个锚点。"""
    s = re.sub(r"[^\w\s-]", "", text.lower())
    s = re.sub(r"[\s_]+", "-", s).strip("-")
    return s[:60].strip("-") or "section"


def _anchor_headings(out: str) -> tuple[str, list[dict]]:
    """给正文里的标题加 id（重名的依次加 -2、-3）。引用块里的标题（整理稿的中文译文）不加，
    它的文字记到前面那个原文标题上，目录里当副标题。"""
    used = set(_RESERVED_IDS)
    next_n: dict[str, int] = {}
    heads: list[dict] = []
    parts, pos, quote, in_tr = [], 0, 0, False
    for m in _HEADING_SCAN_RE.finditer(out):
        tok = m.group(0)
        if tok == "<blockquote>":
            quote += 1
        elif tok == "</blockquote>":
            quote = max(0, quote - 1)
        elif tok == '<div class="tr">':
            in_tr = True
        elif tok == "</div>":
            in_tr = False
        else:
            text = _heading_text(m.group(2))
            if quote or in_tr:
                if in_tr and heads and heads[-1]["paired"] and not heads[-1]["sub"]:
                    heads[-1]["sub"] = text
                continue
            base = _slug(text)
            hid = base
            if hid in used:   # 同名标题依次 -2、-3…；每个 slug 记下一次从哪个数开始，不再每次从 2 数起（几万个同名标题是平方级）
                n = next_n.get(base, 2)
                hid = f"{base}-{n}"
                while hid in used:
                    n += 1
                    hid = f"{base}-{n}"
                next_n[base] = n + 1
            used.add(hid)
            level = int(m.group(1))
            parts += [out[pos:m.start()], f'<h{level} id="{hid}">{m.group(2)}</h{level}>']
            pos = m.end()
            heads.append({"level": level, "id": hid, "text": text, "sub": "",
                          "paired": out.endswith(_ORIG_OPEN, 0, m.start())})
    parts.append(out[pos:])
    return "".join(parts), heads


TOC_MIN = 3     # 少于这么多节不出目录
TOC_MAX = 40    # 多于这么多条时去掉最深的一级


def _toc_entries(heads: list[dict]) -> list[dict]:
    title = next((h for h in heads if h["level"] == 1), None)
    cand = [h for h in heads if h["level"] <= 3 and h is not title]
    # 同一节下面反复出现的标题（文字记录里每段发言前的「🗣️ 某某」）不进目录
    parent_of, stack, counts = {}, [], {}
    for h in cand:
        while stack and stack[-1]["level"] >= h["level"]:
            stack.pop()
        parent_of[h["id"]] = stack[-1]["id"] if stack else ""
        stack.append(h)
        key = (parent_of[h["id"]], h["text"])
        counts[key] = counts.get(key, 0) + 1
    out = [h for h in cand if counts[(parent_of[h["id"]], h["text"])] < 3]
    levels = sorted({h["level"] for h in out})
    if len(out) > TOC_MAX and len(levels) > 1:
        shallower = [h for h in out if h["level"] != levels[-1]]
        if len(shallower) >= TOC_MIN:
            out = shallower
    return out if len(out) >= TOC_MIN else []


def _toc_html(entries: list[dict]) -> tuple[str, str]:
    """同一份目录排两遍：宽屏是左边跟着滚动的侧栏，窄屏是正文上面默认折起的「目录」。CSS 按屏宽只显示一个。
    返回 (侧栏, 顶上折起的)。"""
    if not entries:
        return "", ""
    top = min(e["level"] for e in entries)
    items = "".join(
        f'<li class="d{e["level"] - top}"><a href="#{html.escape(e["id"])}">{html.escape(e["text"])}'
        + (f'<span class="sub">{html.escape(e["sub"])}</span>' if e.get("sub") else "")
        + "</a></li>" for e in entries)
    lst = f'<ol class="toc-list">{items}</ol>'
    return (f'<nav class="toc-side" aria-label="目录"><p class="toc-h">目录</p>{lst}</nav>',
            f'<details class="toc-top"><summary>目录 · {len(entries)} 节</summary>'
            f'<nav aria-label="目录（折叠）">{lst}</nav></details>')


# ---------------------------------------------------------------- 页面

# 顶栏「Aa」：阅读偏好。按钮上的 data-* 由 reader.js 读取，写到 <html> 的同名属性上
_THEMES = [("auto", "自动"), ("kami", "羊皮纸"), ("white", "白"), ("sepia", "米黄"), ("gray", "灰"), ("night", "夜间")]
_FONTS = [("serif", "宋体"), ("sans", "黑体"), ("kai", "楷体")]
_WIDTHS = [("narrow", "窄"), ("normal", "中"), ("wide", "宽")]
# 行间距、段间距：跟 /static/common/read-prefs.js 的 LINE_GAPS、PARA_GAPS 同一份档位（也跟手机一样）
_LINE_GAPS = [("tight", "紧凑"), ("standard", "标准"), ("loose", "舒展"), ("looser", "宽松")]
_PARA_GAPS = [("tight", "紧凑"), ("standard", "标准"), ("loose", "宽松")]
# 对齐：跟 read-prefs.js 的 ALIGNS 同一份，默认左对齐
_ALIGNS = [("left", "左对齐"), ("justify", "两端对齐")]


def _choices(key: str, items: list[tuple[str, str]], cls: str = "") -> str:
    return "".join(f'<button type="button" class="opt {cls}" data-{key}="{v}" aria-pressed="false">{t}</button>'
                   for v, t in items)


_SETTINGS = (
    '<button type="button" class="btn" id="aa" aria-expanded="false" aria-controls="prefs" '
    'aria-label="阅读设置">Aa</button>'
    '<div id="prefs" class="prefs" hidden role="dialog" aria-label="阅读设置">'
    f'<div class="row swatches" role="group" aria-label="配色">{_choices("theme", _THEMES, "sw")}</div>'
    # 在设置页导入并用上了 Typora / Obsidian 主题时才显示（reader.js 填名字）
    '<div class="row custom-theme" id="custom-theme" hidden>'
    '<span class="ct-now">主题：<b id="ct-name"></b></span>'
    '<button type="button" class="opt" id="ct-off">换回内置配色</button></div>'
    f'<div class="row fonts" role="group" aria-label="字体">{_choices("font", _FONTS)}</div>'
    '<div class="row" role="group" aria-label="字号">'
    '<button type="button" class="opt" data-size="-1" aria-label="缩小字号">A−</button>'
    '<output id="size-now" aria-live="polite"></output>'
    '<button type="button" class="opt" data-size="+1" aria-label="放大字号"><span class="big">A+</span></button></div>'
    f'<div class="row" role="group" aria-label="栏宽">{_choices("width", _WIDTHS)}</div>'
    f'<div class="row" role="group" aria-label="行间距"><span class="row-label">行距</span>{_choices("line-gap", _LINE_GAPS)}</div>'
    f'<div class="row" role="group" aria-label="段间距"><span class="row-label">段距</span>{_choices("para-gap", _PARA_GAPS)}</div>'
    f'<div class="row" role="group" aria-label="对齐"><span class="row-label">对齐</span>{_choices("align", _ALIGNS)}</div>'
    '<a class="more-prefs" href="/settings#reading">更多字体、导入主题…</a>'
    '</div>'
)


def _page(title: str, crumbs: list[tuple[str, str]], body: str, *, wide: bool = False,
          actions: str = "", toc: list[dict] | None = None, scripts: tuple[str, ...] = (),
          styles: tuple[str, ...] = (), cloud: bool = False, csp_meta: str = "") -> str:
    """cloud=True：云端文章的只读页。不带 reader.js（它会写阅读记录、调本机接口）、不带任何动作按钮、
    「回到 Spark」、系统设置和「Aa」面板；面包屑只是文字。只剩 read-prefs.js、theme.js（只读写浏览器本地偏好）。"""
    sr = request.script_root
    # 手机上面包屑只留「上一级」：最近的一个能点的上级，跳过单集底下的 notes/speech/transcripts
    # 这一层（从单集回到节目，不回到文件夹列表）；首页没有上级，就留当前这一项
    up = next((i for i in range(len(crumbs) - 1, -1, -1)
               if crumbs[i][1] and crumbs[i][0] not in _KIND_DIRS), len(crumbs) - 1)
    nav = " <span class=\"sep\">/</span> ".join(
        (f'<a href="{html.escape(u)}"' if u and not cloud else "<span") + (' class="up"' if i == up else "")
        + f">{html.escape(t)}" + ("</a>" if u and not cloud else "</span>")
        for i, (t, u) in enumerate(crumbs))
    side, top = _toc_html(toc or [])
    classes = " ".join(c for c in ("wide" if wide else "", "has-toc" if side else "") if c)
    if side:
        body = f'<div class="with-toc">{side}<div class="content">{top}{body}</div></div>'
    if cloud:
        bar = f'<header class="bar"><nav class="crumbs">{nav}</nav></header>'
        reader_js = ""
    else:
        bar = (f'<header class="bar"><a class="home" href="/" aria-label="回到 Spark" title="回到 Spark">←<span> 回到 Spark</span></a>'
               f'<nav class="crumbs">{nav}</nav><div class="actions">{actions}<a class="btn" href="/settings">系统设置</a>{_SETTINGS}</div></header>')
        reader_js = f'<script src="{sr}/static/reader.js"></script>'
    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="reader">
<head>
<meta charset="utf-8" />{csp_meta}
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape("书架 — Spark" if title == "书架" else f"{title} — Spark")}</title>
<link rel="icon" href="/static/icon.png" />
<link rel="stylesheet" href="/static/common/read-prefs.css" />
<link rel="stylesheet" href="{sr}/static/reader.css" />{"".join(f'<link rel="stylesheet" href="{sr}/static/{c}" />' for c in styles)}
<script src="/static/common/read-prefs.js"></script>
<script src="{sr}/static/theme.js"></script>
</head>
<body>
{bar}
<main class="{classes}">
{body}
</main>
{reader_js}{"".join(f'<script src="{sr}/static/{s}"></script>' for s in scripts)}{_MATH_ASSETS.format(sr=sr) if 'class="math"' in body else ""}
</body>
</html>"""


# 有公式的页面才加载 KaTeX（放在仓库里，页面只允许本机脚本）
_MATH_ASSETS = ('\n<link rel="stylesheet" href="{sr}/static/katex/katex.min.css" />'
                '\n<script src="{sr}/static/katex/katex.min.js"></script>'
                '\n<script src="{sr}/static/math.js"></script>')


def _crumbs(rel: str) -> list[tuple[str, str]]:
    # 第一级是阅读页自己的首页；回 Spark 首页的是面包屑左边那个「← 回到 Spark」
    out = [("书架", _url(""))]
    parts = [p for p in rel.split("/") if p]
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        label = p[:-3] if last and p.endswith(".md") else p
        if i == 0 and p == REPORTS:
            label = "笔记洞察报告"
        out.append((label, "" if last else _url("/".join(parts[:i + 1]), is_dir=True)))
    return out


_DATE_PREFIX_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})[ _](.+)$")


def _entry_label(name: str) -> tuple[str, str]:
    stem = name[:-3] if name.endswith(".md") else name
    m = _DATE_PREFIX_RE.match(stem)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", m.group(4)
    return "", stem


_COUNT_CACHE: dict[str, tuple[float, tuple[int, float]]] = {}
_COUNT_CACHE_LOCK = threading.Lock()
COUNT_CACHE_SECONDS = 15.0


def _count_md(path: str) -> tuple[int, float]:
    """目录里 .md 的篇数和最新修改时间。首页对每个节目目录、目录页对每个子目录都要算一遍，
    几十个节目上千期时每次打开都是整库 os.walk；结果缓存十几秒，连着翻页不用重复走。"""
    now = time.monotonic()
    with _COUNT_CACHE_LOCK:
        hit = _COUNT_CACHE.get(path)
        if hit and now - hit[0] < COUNT_CACHE_SECONDS:
            return hit[1]
    n, latest = 0, 0.0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")
                       and not core_layout.in_vault_dir(os.path.join(dirpath, d))]   # 保险箱不数
        for f in filenames:
            if f.endswith(".md") and not f.startswith("."):
                n += 1
                try:
                    latest = max(latest, os.path.getmtime(os.path.join(dirpath, f)))
                except OSError:
                    pass
    with _COUNT_CACHE_LOCK:
        if len(_COUNT_CACHE) > 2000:
            _COUNT_CACHE.clear()
        _COUNT_CACHE[path] = (now, (n, latest))
    return n, latest


# ---- 内容文件夹（节目、会议、订阅）里有什么：只用 core/catalog.py 那一份认法。
# 这里只加缓存，再把认出来的条目、散文档、未归档排成页面和 JSON。

_CATALOG_CACHE: dict[str, tuple[tuple, float, core_catalog.Folder]] = {}
_CATALOG_CACHE_LOCK = threading.Lock()
_HEAD_CACHE: dict[str, tuple[tuple, str]] = {}   # 文件路径 → ((修改时间, 大小), 开头一段)
_HEAD_CACHE_LOCK = threading.Lock()
CATALOG_CACHE_SECONDS = COUNT_CACHE_SECONDS      # 文件夹没动也最多这么久重认一次（文件头改了不动目录的修改时间）
_SUB_LABELS = {"notes": "笔记", "speech": "整理稿", "transcripts": "文字记录"}
# 条目里每个文件的叫法（Mac App 的切换按钮、文件夹页的小链接上显示）
_ROLE_LABELS = {"note": "笔记", "speech": "整理稿", "transcript": "文字记录", "speech_en": "英文整理稿", "article": "正文"}


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _head_cached(path: str) -> str:
    """catalog.scan 要的文件开头一段，按（修改时间、大小、inode）缓存：散文档、没日期的文章每次重认都要读。"""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (st.st_mtime_ns, st.st_size, st.st_ino)   # 带 inode：保留修改时间的原子改写也认得出
    with _HEAD_CACHE_LOCK:
        hit = _HEAD_CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    text = core_catalog.read_head(path)
    with _HEAD_CACHE_LOCK:
        if len(_HEAD_CACHE) > 20000:
            _HEAD_CACHE.clear()
        _HEAD_CACHE[path] = (key, text)
    return text


def _catalog_stamp(path: str) -> tuple:
    out = []
    for p in (os.path.join(path, ".manifest.json"), path, *(os.path.join(path, s) for s in _SUB_LABELS)):
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _catalog(path: str) -> core_catalog.Folder | None:
    """path 归 core/catalog 认（catalog.place）就返回认出来的样子，不归返回 None。
    按处理记录、文件夹和 notes/ speech/ transcripts/ 的修改时间缓存，最多 CATALOG_CACHE_SECONDS 秒。
    处理记录坏了当没有处理记录（同原来的阅读页），不报错。"""
    root = _root()
    if not os.path.isdir(root) or core_catalog.place(path, root) is None:
        return None
    key = os.path.realpath(path)
    stamp = _catalog_stamp(path)
    now = time.monotonic()
    with _CATALOG_CACHE_LOCK:
        hit = _CATALOG_CACHE.get(key)
    if hit and hit[0] == stamp and now - hit[1] < CATALOG_CACHE_SECONDS:
        return hit[2]
    folder = core_catalog.scan(path, root, head=_head_cached, broken_ok=True)
    with _CATALOG_CACHE_LOCK:
        if len(_CATALOG_CACHE) > 2000:
            _CATALOG_CACHE.clear()
        _CATALOG_CACHE[key] = (stamp, now, folder)
    return folder


def _catalog_all() -> list[tuple[str, str, core_catalog.Folder]]:
    """Spark 下归 catalog 认的每个文件夹：(相对 Spark 的路径, 位置, 认出来的样子)。专题文件夹排在前面
    （同一场记在大会和专题两份处理记录里时，先认专题的，同第 12 条）。"""
    root = _root()
    if not os.path.isdir(root):
        return []
    out = []
    for rel, place in sorted(core_catalog.folders(root), key=lambda fp: (-fp[0].count("/"), fp[0])):
        folder = _catalog(os.path.join(root, *rel.split("/")))
        if folder is not None:
            out.append((rel, place, folder))
    return out


def _count_label(folder: core_catalog.Folder) -> str:
    """书架、文件夹页上的数量（补充裁定 3）：数是 catalog.shelf_count（条目 + 散文档，不算未归档），
    单位照原来按文件夹种类写：节目「N 期」、会议「N 个议题」、订阅里的文章和散文档「N 篇」（夹着单集的另写「· N 期」），
    没有处理记录的「N 篇」。"""
    n = core_catalog.shelf_count(folder)
    if folder.kind == "track":
        eps = sum(1 for i in folder.items if i.kind == "episode")
        if eps and n > eps:
            return f"{n - eps} 篇 · {eps} 期"
        return f"{eps} 期" if eps else f"{n} 篇"
    return {"series": f"{n} 期", "summit": f"{n} 个议题"}.get(folder.kind, f"{n} 篇")


def _is_feed_list(path: str, folder: core_catalog.Folder | None) -> bool:
    """订阅文件夹里有文章（有就走剪藏同一套列表页）：信息/<订阅>（老名信息跟进，不是简报），有认出来的文章或散文档。"""
    return (folder is not None and folder.kind == "track" and core_clips._is_feed_folder(_vault_rel(path))
            and (bool(folder.docs) or any(i.kind == "article" for i in folder.items)))


def _item_files(path: str, item: core_catalog.Item) -> list[tuple[str, str]]:
    """一条的文件：[(叫法, 绝对路径)]，主文件在前（catalog.ROLES 的先后）。"""
    return [(_ROLE_LABELS[role], os.path.join(path, *rel.split("/"))) for role, rel in item.files.items()]


def _main_file(path: str, item: core_catalog.Item) -> str:
    return _item_files(path, item)[0][1]


# 节目文件夹里按类型分的子目录
_KIND_DIRS = {"notes": "笔记", "speech": "整理稿", "transcripts": "文字记录", "topics": "专题"}
_INLINE_MD_RE = re.compile(r"\*\*|==|`")


def _file_info(path: str) -> tuple[str, str]:
    """(可读的标题, 日期)。标题取正文第一个「# 」，没有就用 frontmatter 的 title，再没有用文件名；
    日期取文件名前缀 YYYYMMDD，没有就用 frontmatter 的 播出 / date。只读文件开头一段。"""
    date, label = _entry_label(os.path.basename(path))
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(16384)
    except OSError:
        return label, date
    meta, body = _split_frontmatter(head)
    fields = {k: _plain(v) for k, v in meta}
    m = re.search(r"^# (.+)$", body, re.M)
    title = m.group(1) if m else fields.get("title", "")
    title = _INLINE_MD_RE.sub("", _plain(title)).strip() or label.replace("_", " ")
    date = date or next((fields[k][:10] for k in ("播出", "published", "date") if fields.get(k)), "")
    return title, date


def _row(href: str, title: str, date: str = "", kind: str = "", extra: str = "", cls: str = "") -> str:
    kind_html = f'<span class="kind">{html.escape(kind)}</span>' if kind else ""
    cls_attr = f' class="{cls}"' if cls else ""
    return (f'<li{cls_attr}><a href="{html.escape(href)}">'
            f'<span class="date">{html.escape(date)}</span><span class="name">{html.escape(title)}</span>'
            f'{kind_html}</a>{extra}</li>')


def _listing(path: str, *, skip: tuple[str, ...] = (), dirs_only: bool = False) -> str:
    """文件夹里的子目录和 .md。每一项显示可读的标题、日期和类型（笔记 / 整理稿 / 文字记录 / 报告），
    不直接摆文件名。skip 里的名字不列（节目文件夹页上的主页、已经在「单集」里的子目录）。
    子目录归 core/catalog 认的（订阅、专题）数量按 catalog 写，不上书架的订阅不列；别的子目录数里面的 .md。
    dirs_only：只列子目录（节目、会议文件夹页上，顶层的 .md 已经在上面的列表里，或是 catalog 定了不列的）。"""
    dirs, files = [], []
    for name in os.listdir(path):
        if name.startswith(".") or name in skip:
            continue
        full = os.path.join(path, name)
        if os.path.isdir(full):
            dirs.append(name)
        elif name.endswith(".md") and not dirs_only:
            files.append(name)
    rows = []
    for name in sorted(dirs):
        sub = os.path.join(path, name)
        n, _ = _count_md(sub)
        if not n:
            continue   # logs/ 之类没有笔记的目录不列
        folder = _catalog(sub)
        if folder is not None and not folder.visible and core_catalog.place(sub, _root()) != "topic":
            continue   # 只有总览页的订阅：书架上不列，这里也不列
        count = _count_label(folder) if folder is not None else f"{n} 篇"
        label = f"{_KIND_DIRS[name]} · {name}/" if name in _KIND_DIRS else f"{name}/"
        rows.append(f'<li class="dir"><a href="{html.escape(_url(_rel(sub), is_dir=True))}">'
                    f'<span class="name">{html.escape(label)}</span><span class="count">{html.escape(count)}</span></a></li>')
    is_reports = _in(os.path.realpath(path), _reports_root())
    kind = "报告" if is_reports else _KIND_DIRS.get(os.path.basename(path), "")
    infos = {}
    for name in files:
        full = os.path.join(path, name)
        title, date = _file_info(full)
        if title == os.path.basename(path):
            # 标题和文件夹同名的（主页的旧副本之类）用文件名，免得列表里出现两个一样的
            title = _entry_label(name)[1]
        if is_reports and not date:
            date = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(full)))
        infos[name] = (title, date)
    if is_reports and _new_layout() and output_layout.is_brief(_vault_rel(path) + "/x.md"):
        kind = "简报"   # 新布局的 报告/简报/ 里列的是信息简报
    if is_reports:   # 报告名字不带日期前缀：按报告日期、再按修改时间，新的在前
        files.sort(key=lambda n: (infos[n][1], os.path.getmtime(os.path.join(path, n))), reverse=True)
    else:            # 带日期的新的在前；会议的 001_、002_ 按顺序
        dated = sorted((n for n in files if _entry_label(n)[0]), reverse=True)
        files = dated + sorted(n for n in files if not _entry_label(n)[0])
    for name in files:
        full = os.path.join(path, name)
        title, date = infos[name]
        deck = full[:-3] + ".deck.html"
        extra = (f'<a class="aside" href="{html.escape(_url(_rel(deck)))}">演示</a>'
                 if os.path.isfile(deck) else "")
        rows.append(_row(_url(_rel(full)), title, date, kind, extra))
    return f'<ul class="list">{"".join(rows)}</ul>' if rows else '<p class="empty">这个文件夹里没有 Markdown 文件。</p>'


# ---- 节目 / 会议文件夹里的条目：core/catalog 认出来的条目（同一期的笔记、整理稿、文字记录并成一行）和散文档

_LATER_TAG = '<span class="kind later-tag">稍后再读</span>'


def _entry_rows(path: str, items: list[core_catalog.Item], docs: list[core_catalog.Doc]) -> str:
    """条目一行一个（几份稿子的小链接排在后面），散文档跟在后面，顺序就是 catalog 排好的。"""
    rows = []
    for it in items:
        files = _item_files(path, it)
        kinds = "".join(f'<a href="{html.escape(_url(_rel(p)))}">{label}</a>' for label, p in files)
        tag = _LATER_TAG if core_notes.is_later(_file_head(files[0][1])) else ""
        rows.append(_row(_url(_rel(files[0][1])), it.title, it.date, "",
                         f'{tag}<span class="kinds">{kinds}</span>', "ep"))
    for d in docs:
        full = os.path.join(path, *d.path.split("/"))
        tag = _LATER_TAG if core_notes.is_later(_file_head(full)) else ""
        rows.append(_row(_url(_rel(full)), d.title, d.date, "", tag, "ep"))
    return f'<ul class="list episodes-list">{"".join(rows)}</ul>'


def _unfiled_section(path: str, folder: core_catalog.Folder) -> str:
    """未归档（第 3 条）：notes/ speech/ transcripts/ 里处理记录没写到的文件，单独一栏，不算进数量。"""
    if not folder.unfiled:
        return ""
    rows = []
    for rel in folder.unfiled:
        full = os.path.join(path, *rel.split("/"))
        title, date = _file_info(full)
        rows.append(_row(_url(_rel(full)), title, date, _SUB_LABELS.get(rel.split("/", 1)[0], "")))
    return (f'<section id="unfiled" class="episodes"><h2>未归档<span class="count">{len(rows)} 篇</span></h2>'
            f'<p class="lede">子目录里有、处理记录里没有的文件，不算进上面的数量。</p>'
            f'<ul class="list">{"".join(rows)}</ul></section>')


@app.route("/")
def index():
    root = _root()
    if not os.path.isdir(root):
        return _page("书架", [("书架", "")],
                     f'<p class="empty">找不到笔记库里的 Spark 目录：{html.escape(root)}</p>'), 404
    shows = []
    new_layout = _new_layout()
    for name in os.listdir(root):
        full = os.path.join(root, name)
        if name.startswith(".") or name == JOTTINGS_NAME or not os.path.isdir(full):
            continue   # 随手记不是节目：放在最上面的「笔记」那一行
        if new_layout and name == output_layout.REPORTS_DIR:
            continue   # 新布局的 Spark/报告/ 不是节目：下面单独排「笔记洞察报告」和「信息简报」两行
        n, latest = _count_md(full)
        folder = _catalog(full)
        if folder is not None:   # 节目、会议：上不上、数量都按 core/catalog
            if folder.visible:
                shows.append((latest, name, _count_label(folder)))
        elif n:                  # 剪藏、论文、信息跟进（下面一个个订阅才归 catalog 认）：数里面的 .md
            shows.append((latest, name, f"{n} 篇"))
    shows.sort(reverse=True)
    # 剪藏是自己挑的，固定放在最前面；论文跟在剪藏后面
    shows.sort(key=lambda s: {CLIPS_NAME: 0, PAPERS_NAME: 1}.get(s[1], 2))
    rows = "".join(
        f'<li class="dir"><a href="{html.escape(_url(name, is_dir=True))}"><span class="name">{html.escape(name)}</span>'
        f'<span class="count">{html.escape(label)} · '
        f'{time.strftime("%Y-%m-%d", time.localtime(latest))} 更新{_event_suffix(os.path.join(root, name))}</span></a></li>'
        for latest, name, label in shows)
    loose = sorted(f for f in os.listdir(root) if f.endswith(".md") and not f.startswith("."))
    loose_html = "".join(f'<li><a href="{html.escape(_url(f))}"><span class="name">{html.escape(f[:-3])}</span></a></li>'
                         for f in loose)
    reports = _reports_root()
    if os.path.isdir(reports):
        n, latest = _count_md(reports)
        brief_row = ""
        if new_layout:   # 新布局：简报在报告根里面，单独一行，不算进报告篇数
            n, latest = 0, 0.0
            for d in (output_layout.INSIGHT_DIR, output_layout.REVIEW_DIR):
                sub = os.path.join(reports, d)
                if os.path.isdir(sub):
                    k, t = _count_md(sub)
                    n, latest = n + k - _source_copies(sub), max(latest, t)
            brief = os.path.join(reports, output_layout.BRIEF_DIR)
            nb, latest_b = _count_md(brief) if os.path.isdir(brief) else (0, 0.0)
            if nb:
                brief_row = (f'<li class="dir"><a href="{html.escape(_url(f"{REPORTS}/{output_layout.BRIEF_DIR}", is_dir=True))}">'
                             f'<span class="name">信息简报</span>'
                             f'<span class="count">{nb} 篇 · {time.strftime("%Y-%m-%d", time.localtime(latest_b))} 更新</span></a></li>')
        if n or brief_row:
            report_row = brief_row
            if n:
                report_row = (f'<li class="dir"><a href="{html.escape(_url(REPORTS, is_dir=True))}"><span class="name">笔记洞察报告</span>'
                              f'<span class="count">{n} 篇 · {time.strftime("%Y-%m-%d", time.localtime(latest))} 更新</span></a></li>') + brief_row
            # 有剪藏时剪藏在第一项、报告第二项
            if shows and shows[0][1] == CLIPS_NAME:
                first_end = rows.index("</li>") + len("</li>")
                rows = rows[:first_end] + report_row + rows[first_end:]
            else:
                rows = report_row + rows
    # 笔记（随手记 + 读后感）放在第一行
    n_jot = len(core_jottings.list_all(core_vault.vault_root()))
    n_refl = len(core_jottings.reflection_docs(core_vault.vault_root()))
    rows = (f'<li class="dir"><a href="{html.escape(request.script_root)}/jottings"><span class="name">笔记</span>'
            f'<span class="count">随手记 {n_jot} 篇 · 读后感 {n_refl} 篇</span></a></li>') + rows
    # 稍后再读紧跟在笔记后面：各模块里标了「稍后再读」的文章
    n_later = len(_later_items(set()))
    rows = rows.replace("</li>", f'</li><li class="dir"><a href="{html.escape(request.script_root)}/later">'
                        f'<span class="name">稍后再读</span><span class="count">{n_later} 篇</span></a></li>', 1)
    body = (f'<h1>书架</h1><p class="lede">笔记库 Spark 目录下的会议、播客和栏目，按最近更新排列；'
            f'笔记、剪藏和笔记洞察生成的报告、演示排在最前面。</p>'
            f'<ul class="list">{rows}</ul>')
    if loose_html:
        body += f'<h2>其他文件</h2><ul class="list">{loose_html}</ul>'
    return _page("书架", [("书架", "")], body)


@app.route("/f/")
def root_redirect():
    return redirect(_url(""))


@app.route("/open")
def open_path():
    """别的工具只知道文件的绝对路径（比如笔记洞察刚写好的报告、演示），从这里跳到阅读页。"""
    raw = os.path.realpath(os.path.expanduser(request.args.get("path") or ""))
    for base in (_reports_root(), _root()):
        if _in(raw, base) and os.path.isfile(raw) and not any(
                p.startswith(".") for p in os.path.relpath(raw, os.path.realpath(base)).split(os.sep)):
            return redirect(_url(_rel(raw)))
    return _page("打不开", [("Spark", _url(""))],
                 '<h1>阅读页打不开这个文件</h1><p class="lede">阅读页只读笔记库里 Spark 目录和 output 目录下的文件。'
                 '笔记洞察的输出目录改到别处的话，请直接在 Obsidian 或浏览器里打开。</p>'), 404


@app.route("/r/")
@app.route("/r/<path:rel>")
def view_report(rel: str = ""):
    if _new_layout():   # 新布局没有这个第二个根：老地址按别名表跳到 /f/报告/…
        return _legacy_report_redirect(rel)
    if rel.endswith(".deck.html"):
        return _deck_page(rel)
    if ".deck.assets/" in rel or rel.endswith(".deck.assets"):
        return _deck_asset(rel)
    return view(f"{REPORTS}/{rel}")


def _legacy_report_target(rel: str) -> str | None:
    """老地址 /r/<rel>（相对 output/）在新布局里对应的路径（相对 Spark/，不带「Spark/」）；找不到返回 None。
    先查 vault-moves 别名表（files 精确对照、前缀）；表里没有就按报告根的子目录试：复盘/ 原样，别的放洞察分析/。
    演示（x.deck.html、x.deck.assets/…）跟着同名的 x.md 走。"""
    root = core_vault.vault_root()
    old = f"{core_vault.REPORTS_DIRNAME}/{rel}".rstrip("/")
    table = vault_moves.load()
    stem, sep, tail = rel.partition(".deck")
    guesses = [old]
    if sep:   # 演示和配图：按同名报告 x.md 的新位置，换掉文件名
        md_new = vault_moves.resolve_moved(f"{core_vault.REPORTS_DIRNAME}/{stem}.md", table)
        if md_new != f"{core_vault.REPORTS_DIRNAME}/{stem}.md":
            guesses.append(md_new.rsplit("/", 1)[0] + "/" + os.path.basename(stem) + sep + tail)
    cands = []
    for g in guesses:
        moved = vault_moves.resolve_moved(g, table)
        if moved != g:
            cands.append(moved)
    sub = [""] if rel.split("/")[0] == output_layout.REVIEW_DIR else [output_layout.INSIGHT_DIR, ""]
    for d in sub:
        cands.append("/".join(x for x in (output_layout.SPARK_DIRNAME, output_layout.REPORTS_DIR, d, rel) if x).rstrip("/"))
    for c in cands:
        if c.startswith(output_layout.SPARK_DIRNAME + "/") and os.path.exists(os.path.join(root, *c.split("/"))):
            return c[len(output_layout.SPARK_DIRNAME) + 1:]
    return None


def _legacy_report_redirect(rel: str):
    if not rel.strip("/"):
        return redirect(_url(output_layout.REPORTS_DIR, is_dir=True))
    target = _legacy_report_target(rel.strip("/"))
    if target is None:
        abort(404)
    is_dir = os.path.isdir(os.path.join(_root(), *target.split("/")))
    return redirect(_url(target, is_dir=is_dir))


_ASSET_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def _deck_asset(rel: str):
    """演示的配图：x.deck.assets/slide-N.png，演示里用相对路径引用。只给报告目录里、
    紧挨着一份同名 .deck.html 的那个文件夹里的图片文件，别的（包括这个文件夹里的
    非图片、子目录、跳出去的路径）一律 404。"""
    path = _resolve(f"{REPORTS}/{rel}")
    if not path or not os.path.isfile(path) or not _in(path, _reports_root()):
        abort(404)
    folder = os.path.dirname(path)
    ext = os.path.splitext(path)[1].lower()
    if not folder.endswith(".deck.assets") or ext not in _ASSET_EXTS \
            or not os.path.isfile(folder[:-len(".assets")] + ".html"):
        abort(404)
    return send_file(path, mimetype=_ASSET_EXTS[ext])


@app.route("/f/<path:rel>")
def view(rel: str):
    path = _resolve(rel)
    if not path or not os.path.exists(path):
        abort(404)
    rel = _rel(path)
    if rel.endswith(".deck.html") and os.path.isfile(path) and _new_layout() and _in(path, _reports_root()):
        return _deck_page_at(rel)   # 新布局：报告在 /f/ 下，演示也走这里（带高亮的脚本）
    if os.path.isdir(path):
        if not request.path.endswith("/"):
            return redirect(_url(rel, is_dir=True))
        if rel == REPORTS:
            return _page("笔记洞察报告", _crumbs(rel), f"<h1>笔记洞察报告</h1>{_listing(path)}")
        return _dir_page(path, rel)
    if not path.endswith(".md"):
        return send_file(path)
    if request.args.get("raw") == "1":
        # 原文（只读）：Mac App「推荐到广场」在本机去笔记、读图用。路径检查同上（_resolve：不出 Spark/、不给保险箱和点开头的）
        return send_file(path, mimetype="text/markdown; charset=utf-8")
    return _file_page(path, rel)


CLIPS_NAME = os.path.basename(core_clips.CLIPS_DIR)   # Spark/ 下的「剪藏」
PAPERS_NAME = os.path.basename(core_clips.PAPERS_DIR)  # Spark/ 下的「论文」：格式同剪藏
CLIP_NAMES = (CLIPS_NAME, PAPERS_NAME)                # 剪藏式文件夹（core/clips.CLIP_DIRS）
JOTTINGS_NAME = core_jottings.DIRNAME                  # Spark/ 下的「笔记」：随手记


def _feed_clips(name: str, folder: core_catalog.Folder) -> list[dict]:
    """订阅文件夹里的文章和散文档，剪藏列表项的样子（core/clips.load_clips）：哪些篇、先后、标题、日期按 core/catalog
    （文章在前、散文档在后，多一个 date）；标签、一句话、来源、链接这些按各篇的文件头。"""
    by_name = {_nfc(c["name"]): c for c in core_clips.load_clips(core_vault.vault_root(), f"{core_vault.SPARK_DIRNAME}/{name}")}
    rows = ([(i.files["article"], i.title, i.date) for i in folder.items if i.kind == "article"]
            + [(d.path, d.title, d.date) for d in folder.docs])
    out = []
    for rel, title, day in rows:
        c = by_name.get(_nfc(rel)) or {"name": rel, "source": "", "clipped": "", "published": "", "clipped_at": "",
                                       "published_at": "", "tags": [], "tldr": "", "url": "", "later": False, "stub": False}
        out.append(dict(c, name=rel, title=title, date=day))
    return out


def _clips_page(name: str = CLIPS_NAME) -> str:
    """剪藏专页（论文、信息订阅同一个页面，name 是论文，或「信息跟进/<订阅>」）：上面一排标签（带篇数），默认按标签分组（同 core/clips.py 的索引：两篇以上的标签成组，
    剩下的放「其他」）；点了标签只看那一组。每篇显示存的日期、来源和一句话。"""
    rel_dir = f"{core_vault.SPARK_DIRNAME}/{name}"
    feed = name not in CLIP_NAMES
    title = os.path.basename(name)
    folder = _catalog(os.path.join(_root(), name)) if feed else None
    if folder is not None:   # 订阅：哪些篇、先后、标题、日期按 core/catalog；标签、一句话、来源按文件头
        items = _feed_clips(name, folder)
    else:
        items = sorted(core_clips.load_clips(core_vault.vault_root(), rel_dir), key=core_clips.order_clipped, reverse=True)
    picked = (request.args.get("tag") or "").strip()
    count: dict[str, int] = {}
    for c in items:
        for t in set(c["tags"]):
            count[t] = count.get(t, 0) + 1
    tags = sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))

    def chip(tag: str, label: str) -> str:
        href = "?" + urllib.parse.urlencode({"tag": tag}) if tag else "?"
        cur = ' aria-current="page"' if tag == picked else ""
        return f'<a href="{html.escape(href)}"{cur}>{html.escape(label)}</a>'

    def rows(cs: list[dict]) -> str:
        out = []
        for c in cs:
            meta = f'<span class="kind">{html.escape(c["source"])}</span>' if c["source"] else ""
            if c.get("later"):
                meta += _LATER_TAG
            tldr = f'<p class="clip-tldr">{html.escape(c["tldr"])}</p>' if c["tldr"] else ""
            out.append(f'<li class="clip"><a href="{html.escape(_url(name + "/" + c["name"]))}">'
                       f'<span class="date">{html.escape(c.get("date", c["published"] or c["clipped"]) if feed else c["clipped"])}</span><span class="name">{html.escape(c["title"])}</span>'
                       f'{meta}</a>{tldr}</li>')
        return f'<ul class="list clips">{"".join(out)}</ul>'

    lede = ("订阅来的文章" if feed else "在手机上分享进来存下的文章" if name == CLIPS_NAME else "存下的论文")
    parts = [f'<h1>{html.escape(title)}</h1><p class="lede">{lede}，共 {len(items)} 篇。'
             f'按标签分组，一篇可能出现在几个标签下；组里新存的在前。</p>']
    if name == PAPERS_NAME:   # 添加论文：贴链接，或选一个 PDF 文件上传（static/papers.js）
        api = html.escape(request.script_root + "/api")
        parts.append(f'<form class="add-paper" data-api="{api}"><strong>添加论文</strong>'
                     '<input type="url" name="url" placeholder="arXiv 或 PDF 链接" aria-label="论文链接">'
                     '<button type="submit" class="btn">粘贴链接</button>'
                     '<label class="btn">选 PDF 文件<input type="file" name="file" accept="application/pdf,.pdf" hidden></label>'
                     '<span class="add-paper-status" role="status"></span></form>')
    heads: list[dict] = []
    home = os.path.join(_root(), name, title + ".md")
    if feed and os.path.isfile(home):   # 订阅的总览页不在文章列表里，从这里进
        parts.append(f'<p class="lede"><a href="{html.escape(_url(name + "/" + title + ".md"))}">订阅总览</a></p>')
    if not items:
        parts.append('<p class="empty">还没有剪藏。在手机的微信或 Safari 里分享 → Spark → 「存到剪藏」。</p>' if name == CLIPS_NAME
                     else '<p class="empty">还没有文章。</p>' if feed else '<p class="empty">还没有论文。</p>')
    else:
        if tags:
            parts.append('<nav class="tagbar" aria-label="按标签看">' + chip("", f"全部 {len(items)}")
                         + "".join(chip(t, f"{t} {n}") for t, n in tags) + "</nav>")
        if picked:
            members = [c for c in items if picked in c["tags"]]
            parts.append(f'<h2>{html.escape(picked)}<span class="count">{len(members)} 篇</span></h2>{rows(members)}')
        else:
            groups = [t for t, n in tags if n >= 2]
            rest = [c for c in items if not any(t in groups for t in c["tags"])]
            sections = [(g, [c for c in items if g in c["tags"]]) for g in groups]
            if rest:
                sections.append(("其他" if groups else "全部", rest))
            for i, (g, members) in enumerate(sections):
                hid = f"tag-{i}"
                heads.append({"level": 2, "id": hid, "text": g, "sub": ""})
                parts.append(f'<h2 id="{hid}">{html.escape(g)}<span class="count">{len(members)} 篇</span></h2>{rows(members)}')
    if folder is not None:   # 同一个订阅里夹着的单集（播客、视频节目）：文章之外照旧列单集
        eps = [i for i in folder.items if i.kind == "episode"]
        if eps:
            parts.append(f'<section id="episodes" class="episodes"><h2>单集<span class="count">{len(eps)} 期</span></h2>'
                         f"{_entry_rows(os.path.join(_root(), name), eps, [])}</section>")
            heads.append({"level": 2, "id": "episodes", "text": "单集", "sub": ""})
        unfiled = _unfiled_section(os.path.join(_root(), name), folder)
        if unfiled:
            parts.append(unfiled)
            heads.append({"level": 2, "id": "unfiled", "text": "未归档", "sub": ""})
    index = os.path.join(_root(), name, core_clips.INDEX_NAME)
    actions = _actions(f"{name}/{core_clips.INDEX_NAME}") if not feed and os.path.isfile(index) else ""
    return _page(title, _crumbs(name), "".join(parts), actions=actions, toc=_toc_entries(heads),
                 scripts=("papers.js",) if name == PAPERS_NAME else ())


# ---------------------------------------------------------------- 会议时间（core/summit_dates.py）

_EVENT_CACHE: dict[str, tuple[float, dict | None]] = {}
_EVENT_CACHE_LOCK = threading.Lock()


def _event_info(path: str) -> dict | None:
    """会议文件夹的日期：{start, end, source, label, text}；text 是「会议时间：…」（手动填的、议程的）或
    「视频发布：…」（从视频发布日期现推的，不是会议时间）。不是会议、不知道返回 None。按处理记录的修改时间缓存。"""
    folder = _catalog(path)
    if folder is None or folder.kind != "summit":
        return None
    manifest = core_manifest.path(path)
    try:
        mtime = os.path.getmtime(manifest)
    except OSError:
        return None
    with _EVENT_CACHE_LOCK:
        hit = _EVENT_CACHE.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = core_manifest.load(path)
    except core_manifest.ManifestCorrupt:
        data = None
    r = summit_dates.resolve(data)
    info = _event_json(r)
    with _EVENT_CACHE_LOCK:
        _EVENT_CACHE[path] = (mtime, info)
    return info


def _event_json(r: dict | None) -> dict | None:
    return dict(r, label=summit_dates.label(r["start"], r["end"]), text=summit_dates.display(r)) if r else None


def _event_suffix(path: str) -> str:
    info = _event_info(path)
    return f" · {html.escape(info['text'])}" if info else ""


def _event_folder(rel: str) -> str | None:
    """能改会议时间的文件夹：会议/X（新布局）或 Spark/ 下面第一层（老布局）、有处理记录、是会议（不是播客、信息、剪藏）。"""
    rel = rel.strip("/")
    if not rel or rel in CLIP_NAMES or not core_layout.is_show_folder(rel):
        return None
    path = _resolve(rel)
    if not path or not os.path.isdir(path):
        return None
    if os.path.realpath(path) != os.path.realpath(os.path.join(_root(), *rel.split("/"))):
        return None
    folder = _catalog(path)
    if not os.path.isfile(core_manifest.path(path)) or folder is None or folder.kind != "summit":
        return None
    return path


def _event_block(path: str, rel: str) -> str:
    """会议文件夹页标题下面：会议时间，和「改会议时间」（两个日期，结束可以不填；手动填过的能恢复自动）。"""
    if _event_folder(rel) is None:
        return ""
    info = _event_info(path)
    manual = bool(info and info["source"] == "manual")
    # 真的会议时间（手动填的、议程的）才算填了；只有视频发布日期的，照样显示「视频发布：…」，再请人填会议时间
    known = bool(info and info["source"] in summit_dates.STORED_SOURCES)
    shown = html.escape(info["text"]) if info else "会议时间：还没填"
    if info and not known:
        shown += "</p><p class=\"ed-now\">会议时间：还没填"
    start = html.escape(info["start"]) if known else ""
    end = html.escape(info["end"]) if known and info["end"] != info["start"] else ""
    reset = ('<button type="button" class="btn ed-reset">恢复自动</button>' if manual else "")
    return (f'<div class="event-dates" data-api="{html.escape(request.script_root)}/api" data-folder="{html.escape(rel)}">'
            f'<p class="ed-now">{shown}</p>'
            f'<details class="ed-edit"><summary>{"改会议时间" if known else "填会议时间"}</summary>'
            f'<form class="ed-form"><label>开始 <input type="date" name="start" required value="{start}"></label> '
            f'<label>结束 <input type="date" name="end" value="{end}"></label> '
            f'<button type="submit" class="btn">保存</button>{reset}'
            f'<span class="ed-msg" role="status" aria-live="polite"></span>'
            f'<p class="ed-hint">只开一天的结束可以不填。</p></form></details></div>'
            f'<script src="{html.escape(request.script_root)}/static/event-dates.js" defer></script>')


def _dir_page(path: str, rel: str):
    name = os.path.basename(path)
    if rel in CLIP_NAMES:
        return _clips_page(rel)
    if rel == JOTTINGS_NAME:   # 随手记的文件夹：换成笔记页
        return redirect(f"{request.script_root}/jottings")
    folder = _catalog(path)    # 节目、会议、订阅、专题：里面有什么只按 core/catalog
    if _is_feed_list(path, folder):   # 信息订阅里的文章同剪藏一个列表页
        return _clips_page(rel)
    home = os.path.join(path, name + ".md")
    has_home = os.path.isfile(home)
    listed = folder is not None and bool(folder.items or folder.docs or folder.unfiled)
    if not has_home and not listed:
        kind = _KIND_DIRS.get(name)
        heading = f"{os.path.basename(os.path.dirname(path))} · {kind}" if kind else name
        return _page(heading, _crumbs(rel), f"<h1>{html.escape(heading)}</h1>{_listing(path)}")
    # 节目 / 会议文件夹：先是条目列表（catalog 认出来的条目，再是散文档），再是未归档，再是主页（节目总结），最后是子目录。
    # 主页里「全部单集」那一节和上面的列表重复，不再排；顶层的 .md 都已经在列表里（或是 catalog 定了不列的），不再列。
    view = "home" if listed else ""
    title, body, heads = _doc(home, view=view) if has_home else (name, "", [])
    title = title or name
    parts = []
    if listed:
        heading = "文档" if not folder.items else "议题" if folder.kind == "summit" else "单集"
        parts.append(f"<h1>{html.escape(title)}</h1>{_event_block(path, rel)}"
                     f'<section id="episodes" class="episodes"><h2>{heading}<span class="count">{html.escape(_count_label(folder))}</span></h2>'
                     f"{_entry_rows(path, folder.items, folder.docs)}</section>")
        extra = [{"level": 2, "id": "episodes", "text": heading, "sub": ""}]
        unfiled = _unfiled_section(path, folder)
        if unfiled:
            parts.append(unfiled)
            extra.append({"level": 2, "id": "unfiled", "text": "未归档", "sub": ""})
        heads = extra + heads
    if has_home:
        parts.append(_article(home, body, view=view))
    listing = _listing(path, skip=(name + ".md",), dirs_only=folder is not None)
    if "<li" in listing:
        parts.append(f'<section class="files"><h2>文件夹</h2>{listing}</section>')
    actions = _actions(_rel(home)) if has_home else ""
    return _page(title, _crumbs(rel), "".join(parts), actions=actions, toc=_toc_entries(heads))


_HOME_DUP_RE = re.compile(r'<h2 id="[^"]*">(?:全部单集|议题列表)[^<]*</h2>.*?(?=<h[12][ >]|\Z)', re.S)
_FIRST_H1_RE = re.compile(r'<h1 id="[^"]*">(?:(?!</h1>).)*</h1>\n?', re.S)


def _doc(path: str, *, view: str = "") -> tuple[str, str, list[dict]]:
    """读一篇排成 (标题, 正文 HTML, 标题列表)。view="home"：节目文件夹页上的主页，页面自己出标题和单集列表，
    这里去掉主页的大标题和「全部单集 / 议题列表」一节。页面和高亮后换上的正文都走这里，两边一致。"""
    rel = _rel(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    # 整理稿都是对照稿；剪藏和信息文章只有译过的外文文章是，按内容判断（core/track_translate.py）
    content_judged = rel.startswith(tuple(n + "/" for n in CLIP_NAMES)) or core_track.is_article_path(_vault_rel(path))
    bilingual = True if "/speech/" in f"/{rel}" else (None if content_judged else False)
    reflection = None
    can_draft = False
    if view != "home" and core_notes.annotatable(_vault_rel(path)):
        reflection = _reflection(text)
        # 有划线或批注、也配好了模型，读后感卡上才给「让模型起个草稿」（同手机）
        can_draft = bool(core_notes.MARK_TEXT_RE.search(text) or _NOTE_DEF_RE.search(text)) and _draft_model()[1] is not None
        r = _reflection_range(text)
        if r:
            text = text[:r[0]] + text[r[1]:]
    title, out, heads = _render(text, os.path.dirname(path), bilingual=bilingual,
                                date_hint=_entry_label(os.path.basename(path))[0])
    if view != "home" and core_clips.is_paper_path(_vault_rel(path)):
        out = _paper_panes(_fold_references(out, heads, text), heads, text)
    if reflection is not None:
        out += _reflection_card(reflection, os.path.dirname(path), can_draft)
    if view == "home":
        out = _HOME_DUP_RE.sub("", _FIRST_H1_RE.sub("", out, count=1))
        heads = [h for h in heads if f' id="{h["id"]}"' in out]
    return title, out, heads


def _fold_references(out: str, heads: list[dict], text: str) -> str:
    """论文的参考文献一节包进默认折起的 <details class="refs">：标题（h2）做 summary，内容留在页面里，
    到下一个 h2（附录、追问）或文末为止。标题的选法就是写摘要时截断用的那个（clip_compose.before_references）；
    对不上（标题落在引用块里、数量不符）就不折，原样返回。只多包一层标签，文字和顺序不动，划线照旧。"""
    body = core_paper_read.paper_body(text)
    before = clip_compose.before_references(body)
    if len(before) == len(body):
        return out
    is_ref = clip_compose._REFERENCES_HEAD_RE.match
    skip = sum(1 for ln in before.split("\n") if is_ref(ln.strip().lower()))
    total = sum(1 for ln in body.split("\n") if is_ref(ln.strip().lower()))
    h2 = [h for h in heads if h["level"] == 2]
    start = next((i for i, h in enumerate(h2) if h["text"] == "正文"), None)
    if start is None:
        return out
    refs = [i for i in range(start + 1, len(h2)) if is_ref("## " + h2[i]["text"].lower())]
    if len(refs) != total or skip >= len(refs):
        return out
    i = refs[skip]
    a = out.find(f'<h2 id="{h2[i]["id"]}">')
    if a < 0 or out[:a].endswith(_ORIG_OPEN):
        return out
    b = out.find(f'<h2 id="{h2[i + 1]["id"]}">', a) if i + 1 < len(h2) else len(out)
    m = re.compile(r"<h2 id=\"[^\"]*\">.*?</h2>", re.S).match(out, a)
    if b < 0 or not m or m.end() > b:
        return out
    return (out[:a] + f'<details class="refs"><summary>{m.group(0)}</summary>' + out[m.end():b] + "</details>\n" + out[b:])


# ---- 论文的三个页签（core/paper_read.py）：导读（「## 摘要」，存进来的「## 追问」也排在这一页）、原文（「## 正文」）、
# PDF（原件，本机有才给）。两个文字页签是同一篇正文 HTML 里的两块，切换只是显示哪一块（data-pane），划线、批注照旧；
# PDF 页签是正文外面的一个 iframe，划线重排正文时不动它。

def _paper_panes(out: str, heads: list[dict], text: str) -> str:
    """把论文排好的正文分成导读、原文两块。缺「## 摘要」或「## 正文」、或者标题落在对照排版里，原样返回（不分页）。"""
    h2 = [h for h in heads if h["level"] == 2]
    s = next((h for h in h2 if h["text"] == "摘要"), None)
    o = next((h for h in h2[h2.index(s) + 1:] if h["text"] == "正文"), None) if s else None
    if not o:
        return out
    q = None
    if core_paper_read.followup_head(text):
        q = next((h for h in reversed(h2[h2.index(o) + 1:]) if h["text"] == core_paper_read.HEADING), None)
    pos = [out.find(f'<h2 id="{h["id"]}">') for h in (s, o) + ((q,) if q else ())]
    if any(p < 0 or out[:p].endswith(_ORIG_OPEN) for p in pos) or pos != sorted(pos):
        return out
    end = pos[2] if q else len(out)
    return (out[:pos[0]] + '<div class="paper-pane" data-pane="guide">' + out[pos[0]:pos[1]] + out[end:] + "</div>"
            + '<div class="paper-pane" data-pane="text">' + out[pos[1]:end] + "</div>")


def _paper_tabs(path: str) -> tuple[str, str, str]:
    """（页签条, PDF 那一页, 默认页签）。PDF 页签只在本机确实有原件时给；默认页签见 core/paper_read.tabs。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return "", "", "guide"
    key = core_paper_read.pdf_key(text)
    here = bool(key) and core_paper_read.pdf_file(core_vault.vault_root(), key) is not None
    tabs, start = core_paper_read.tabs(text, here)
    labels = {"guide": "导读", "text": "原文", "pdf": "PDF"}
    buttons = "".join(f'<button type="button" role="tab" data-pane="{t}" aria-selected="{"true" if t == start else "false"}">'
                      f'{labels[t]}</button>' for t in tabs)
    bar = f'<div class="paper-tabs" role="tablist" aria-label="论文">{buttons}</div>'
    pdf = ""
    if "pdf" in tabs:
        src = f"{request.script_root}/api/paper_pdf?" + urllib.parse.urlencode({"key": key})
        # iframe 的地址等第一次切到 PDF 页签时才填上（data-src），不切就不读这份 PDF
        attr = f'src="{html.escape(src)}"' if start == "pdf" else f'data-src="{html.escape(src)}"'
        pdf = (f'<div class="paper-pdf"{"" if start == "pdf" else " hidden"}><iframe title="PDF 原件" {attr}></iframe>'
               f'<p class="paper-pdf-open"><a href="{html.escape(src)}" target="_blank" rel="noopener">在新窗口打开 PDF</a></p></div>')
    return bar, pdf, start


def _paper_ask(path: str) -> str:
    """论文的「追问」：对话框（apps/review/static/discuss.js 的 SparkChat），回答由复盘那边的任务表跑（/review/api/paper_ask）。"""
    return (f'<section class="paper-ask" aria-labelledby="paper-ask-h" data-paper="{html.escape(_vault_rel(path))}" '
            f'data-ask="/review/api/paper_ask" data-progress="/review/api/progress/">'
            '<h2 id="paper-ask-h">追问</h2>'
            '<p class="hint">只根据这篇论文回答，文中没有的会直接说没有。问完点「存进本文」，问答写进这篇末尾的「追问」一节。</p>'
            '<div class="chat"></div></section>'
            '<script src="/review/static/discuss.js"></script>')


def _actions(rel: str) -> str:
    vault = core_vault.vault_root()
    path = _resolve(rel) or ""
    file_in_vault = os.path.relpath(path, os.path.realpath(vault)).replace(os.sep, "/")
    obs = "obsidian://open?" + urllib.parse.urlencode(
        {"vault": os.path.basename(vault.rstrip("/")), "file": file_in_vault}, quote_via=urllib.parse.quote)
    # 手机上顶栏窄，class="lg" 的字藏起来，只剩「Obsidian」「演示」；读屏仍读完整的名字
    out = (f'<a class="btn" href="{html.escape(obs)}" aria-label="在 Obsidian 打开">'
           '<span class="lg">在 </span>Obsidian<span class="lg"> 打开</span></a>')
    deck = path[:-3] + ".deck.html" if path.endswith(".md") else ""
    if deck and os.path.isfile(deck):
        out = (f'<a class="btn" href="{html.escape(_url(_rel(deck)))}" aria-label="看演示">'
               '<span class="lg">看</span>演示</a>') + out
    return out


def _later_button(path: str) -> str:
    """顶栏的「稍后再读 / 移出稍后再读」：能做笔记的都有；一期节目记在该记的那份稿子上（_episode_target）。"""
    if not core_notes.annotatable(_vault_rel(path)):
        return ""
    target = _episode_target(path)
    on = core_notes.is_later(_file_head(target))
    return (f'<button type="button" class="btn later-toggle" data-api="{html.escape(request.script_root)}/api" '
            f'data-path="{html.escape(_rel(target))}" data-on="{"1" if on else "0"}" aria-pressed="{"true" if on else "false"}">'
            f'{"移出稍后再读" if on else "稍后再读"}</button>')


def _stub_note(path: str) -> str:
    """占位剪藏（存了链接、正文还没抓到）：正文上面一句说明和「补抓正文」。"""
    if not core_clips.is_article_path(_vault_rel(path)) or not core_notes.is_stub(_file_head(path)):
        return ""
    return (f'<div class="stub-note" data-api="{html.escape(request.script_root)}/api" data-path="{html.escape(_rel(path))}">'
            '<p>这篇存的时候正文没抓到，现在只有标题和原文链接。</p>'
            '<p><button type="button" class="btn stub-refetch">补抓正文</button>'
            '<span class="stub-msg" role="status" aria-live="polite"></span></p></div>')


_META_LIST_RE = re.compile(r'(<ul class="meta-list">.*?)(</ul>)', re.S)


def _with_side_remark(body: str, path: str) -> str:
    """旁路文件里的备注（单集、旧信息文章）：文档信息里多一行「备注：…」。文件里的备注本来就在说明行里，不重复加。"""
    try:
        rel = _vault_rel(path)[len(core_vault.SPARK_DIRNAME) + 1:]
        loc = core_remarks.locate(rel)
        note = core_remarks.get_item(loc[1], loc[2]) if loc[0] == "item" else ""
    except (core_remarks.RemarkError, OSError):
        return body
    if not note:
        return body
    li = f"<li>备注：{html.escape(note)}</li>"
    m = _META_LIST_RE.search(body)
    if m:
        return body[:m.start()] + m.group(1) + li + m.group(2) + body[m.end():]
    if '<details class="docmeta">' in body:
        return body.replace("</details>", f'<ul class="meta-list">{li}</ul></details>', 1)
    block = f'<details class="docmeta"><summary>文档信息</summary><ul class="meta-list">{li}</ul></details>\n'
    i = body.find("</h1>")
    return block + body if i < 0 else body[:i + 5] + "\n" + block + body[i + 5:]


def _file_page(path: str, rel: str):
    title, body, heads = _doc(path)
    body = _with_side_remark(body, path)
    wide = 'class="pair' in body   # 也算 "pair pair-item"（只有列表项对照的文章）
    actions = _later_button(path) + _actions(rel)
    back, styles = _fold_back(), ()
    if back:   # 从折叠组的综述页点进来（?fold=<规则 id>）：正文上面给「回到〈组名〉」
        styles = ("fold.css",)
    if core_jottings.is_path(_vault_rel(path)):   # 随手记：顶栏多一个「编辑」，改标题和正文
        edit = f"{request.script_root}/jottings/edit?" + urllib.parse.urlencode({"path": rel})
        actions = f'<a class="btn" href="{html.escape(edit)}">编辑</a>' + actions
    if core_clips.is_paper_path(_vault_rel(path)):   # 论文：导读 / 原文 / PDF 三个页签，正文后面是追问
        bar, pdf, start = _paper_tabs(path)
        article = _article(path, body).replace("<article ", f'<article data-pane="{start}" ', 1)
        return _page(title or os.path.basename(path)[:-3], _crumbs(rel),
                     back + _stub_note(path) + bar + article + pdf + _paper_ask(path) + _related_section(path, rel),
                     wide=wide, actions=actions, toc=_toc_entries(heads), scripts=("later.js", "paper-read.js", "related.js", "public-share.js"),
                     styles=styles)
    return _page(title or os.path.basename(path)[:-3], _crumbs(rel),
                 back + _stub_note(path) + _article(path, body) + _related_section(path, rel), wide=wide, actions=actions,
                 toc=_toc_entries(heads), scripts=("later.js", "related.js", "public-share.js"), styles=styles)


# ---------------------------------------------------------------- 相关推荐（core/related.py）

RELATED_KINDS = ("剪藏", "论文", "信息文章", "单集小结", "整理稿", "文字记录")   # 能成为条目的文件种类
RELATED_TTL = 60.0   # 秒。条目元信息（标题、日期）最多缓存这么久
_RELATED: dict = {}
_RELATED_LOCK = threading.Lock()


def _related_section(path: str, rel: str) -> str:
    """文末的「相关推荐」占位：放在 <article> 外面（编辑后 reader.js 会整段换掉 article.doc 的内容），
    内容由 related.js 取接口后填，没有结果就一直藏着。总览页、简报、报告、随手记、复盘不是条目，不放。"""
    if core_search.kind_of(_vault_rel(path)) not in RELATED_KINDS:
        return ""
    api = f"{request.script_root}/api/related?" + urllib.parse.urlencode({"path": rel})
    return f'<section class="related" hidden data-related="{html.escape(api)}"><h2>相关推荐</h2><ul class="related-list"></ul></section>'


def _related_meta() -> tuple:
    """(条目元信息 {相对 Spark/ 的主文件: 条目}, 节目文件 → 主文件)。all_items 要走一遍整个笔记库，所以缓存在进程里：
    .tags.json 或 .related.json 改了、笔记库登记了「说不清范围的改动」（mark_dirty）或超过 RELATED_TTL 就重读。
    整个检查加重读在一把锁里，同时来几个请求也只读一次。"""
    root = core_vault.vault_root()
    mtimes = []
    for p in (core_tags.path(root), core_related_store.path(root)):
        try:
            mtimes.append(os.stat(p).st_mtime_ns)
        except OSError:
            mtimes.append(0)
    stamp = (root, *mtimes, core_search._DIRTY[0])
    with _RELATED_LOCK:
        hit = _RELATED.get("meta")
        if hit and hit["stamp"] == stamp and time.monotonic() - hit["at"] < RELATED_TTL:
            return hit["items"], hit["siblings"]
        try:
            items = core_tags.all_items(root, core_tags.load(root))
        except (OSError, ValueError):
            items = []
        # 同一期的整理稿、文字记录归到这一期的主文件（小结）上：哪些文件是同一期按 core/catalog
        siblings: dict[str, str] = {}
        for rel, _place, folder in _catalog_all():
            for item in folder.items:
                paths = [_nfc(f"{rel}/{p}") for p in item.files.values()]
                for p in paths[1:]:
                    siblings.setdefault(p, paths[0])
        by_path = {}
        for it in items:
            by_path.setdefault(it["path"], it)
        _RELATED["meta"] = {"stamp": stamp, "at": time.monotonic(), "items": by_path, "siblings": siblings}
        return by_path, siblings


def _related_docs() -> dict | None:
    """Spark/.related.json 的 docs（按修改时间和大小缓存解析结果）。文件还没有：None。"""
    p = core_related_store.path()
    try:
        st = os.stat(p)
    except OSError:
        return None
    key = (p, st.st_mtime_ns, st.st_size)
    with _RELATED_LOCK:
        hit = _RELATED.get("file")
        if hit and hit["key"] == key:
            return hit["docs"]
    docs = core_related_store.load()["docs"]
    with _RELATED_LOCK:
        _RELATED["file"] = {"key": key, "docs": docs}
    return docs


@app.route("/api/related")
def api_related():
    """文末的相关推荐：{items: [{title, url, group, source, date, reason}]}，读电脑算好的 Spark/.related.json
    （core/related_store），请求里不现算。路径不对返回 400；不是条目、文件坏了都返回空列表，不报错；
    文件还没有就返回空列表，并在后台排一次重算。推荐的那篇已经不在了就跳过。"""
    rel = request.args.get("path") or ""
    path = _resolve(rel)
    if not path:
        return jsonify(error="路径不对"), 400
    rel = _rel(path)
    docs = _related_docs()
    if docs is None:
        core_related_store.refresh_async()
        return jsonify(items=[])
    meta, siblings = _related_meta()
    if rel not in docs and rel not in meta:
        rel = siblings.get(_nfc(rel), rel)
    out = []
    for r in docs.get(rel, []):
        it = meta.get(r["p"])
        full = os.path.join(_root(), *r["p"].split("/"))
        if it is None or not os.path.isfile(full):
            continue
        out.append({"title": it.get("title") or "", "url": _link(full),
                    "group": core_related.GROUPS.get(it.get("type"), ""), "source": it.get("source") or "",
                    "date": it.get("date") or "", "reason": r["r"]})
    return jsonify(items=out)


@app.route("/later")
def later_page():
    """稍后再读：各模块里标了「稍后再读」的文章，按加入时间从新到旧。读完点「移出稍后再读」，文章留在原来的地方。"""
    items = _later_items(_read_paths())
    sr = request.script_root
    esc = html.escape
    rows = []
    for i in items:
        when = doctime.parse(i["laterAt"])
        added = doctime.local(when).strftime("%Y-%m-%d") if isinstance(when, datetime) else ""
        kind = i["show"] or ""
        tag = '<span class="kind">正文还没抓到</span>' if i.get("stub") else ""
        rows.append(f'<li class="clip"><a href="{esc(i["files"][0]["url"])}"><span class="date">{esc(added)}</span>'
                    f'<span class="name">{esc(i["title"])}</span><span class="kind">{esc(kind)}</span>{tag}</a>'
                    f'<p class="clip-tldr"><button type="button" class="btn later-remove" data-api="{esc(sr)}/api" '
                    f'data-path="{esc(i["id"])}">移出稍后再读</button></p></li>')
    body = ('<h1>稍后再读<span class="count" data-later-count>' + f'{len(items)} 篇</span></h1>'
            '<p class="lede">剪藏、播客和会议的单集、信息里的文章、报告、随手记……标了「稍后再读」的都在这里，'
            '新加的在前。读完点「移出稍后再读」，文章还在原来的地方。</p>')
    body += f'<ul class="list clips later-list">{"".join(rows)}</ul>' if rows else '<p class="empty">稍后再读里还没有文章。</p>'
    return _page("稍后再读", [("书架", _url("")), ("稍后再读", "")], f'<div class="later">{body}</div>',
                 scripts=("later.js",))


def _log_read(path: str) -> None:
    """记一笔阅读记录，复盘用（core/readlog.py）。"""
    rel = _vault_rel(path)
    parts = rel.split("/")
    kind = next((k for d, k in (("notes", "note"), ("speech", "speech"), ("transcripts", "transcript")) if d in parts),
                "article" if core_layout.layer_of(core_layout.spark_rel(rel) or "") == "track" else "doc")
    core_readlog.record_desktop(rel, kind)


def _mtime(path: str) -> str:
    return str(os.stat(path).st_mtime_ns)


# 判正文语言时不算的块：折起的元信息、代码、公式、读后感卡（那是读者自己写的）、脚本样式
_LANG_SKIP_RE = re.compile(
    r'<(pre|code|script|style)\b[^>]*>.*?</\1>|<details class="docmeta">.*?</details>'
    r'|<section class="reflection"[^>]*>.*?</section>|<(span|div)[^>]*class="math[^"]*"[^>]*>.*?</\2>', re.S)
_LANG_TAG_RE = re.compile(r"<[^>]+>")
_LANG_URL_RE = re.compile(r"(?:https?://|www\.)\S+")
_LANG_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_LANG_LATIN_RE = re.compile(r"[A-Za-z]")
EN_MIN_LATIN = 200      # 拉丁字母少于这个数就不判（太短，不如按中文排）
EN_MAX_CJK_SHARE = 0.10  # 汉字占（汉字 + 拉丁字母）不到这个比例才算英文


def body_language(body_html: str) -> str:
    """判一篇文档的正文主要是不是英文：是返回 "en"，否则 ""。只数文档自己的正文：去掉元信息、代码、公式、
    读后感、网址和标签；拉丁字母至少 200 个，汉字占 10% 以下才算英文。中英对照稿有中文译文，汉字够多，按中文排。"""
    text = _LANG_SKIP_RE.sub(" ", body_html)
    text = html.unescape(_LANG_TAG_RE.sub(" ", text))
    text = _LANG_URL_RE.sub(" ", text)
    cjk = len(_LANG_CJK_RE.findall(text))
    latin = len(_LANG_LATIN_RE.findall(text))
    if latin < EN_MIN_LATIN or cjk >= EN_MAX_CJK_SHARE * (cjk + latin):
        return ""
    return "en"


def _article(path: str, body: str, *, view: str = "") -> str:
    """正文外面这一层带上高亮 / 摘录要用的信息：哪个文件、打开时的修改时间、按哪种排法（高亮后重排正文要一致）。"""
    rel = _rel(path)
    excerptable = "false" if rel == EXCERPTS_NAME else "true"
    view_attr = f' data-view="{view}"' if view else ""
    # 能不能批注、撤销、写读后感由服务端定（core/annotations.annotatable），脚本不按路径猜
    notes = "true" if view != "home" and core_notes.annotatable(_vault_rel(path)) else "false"
    # 文章（剪藏、论文、信息文章）：图片能重下、删除（core/clips.is_article_path），脚本不按路径猜
    article = "true" if core_clips.is_article_path(_vault_rel(path)) else "false"
    lang_attr = ' lang="en"' if body_language(body) == "en" else ""   # 页面还是 zh-CN，只有这篇正文标英文（行距收紧用）
    return (f'<article class="doc"{lang_attr} data-path="{html.escape(rel)}" data-mtime="{_mtime(path)}" '
            f'data-api="{request.script_root}/api" data-excerptable="{excerptable}" data-notes="{notes}" data-article="{article}"{view_attr}>{body}</article>')


def _render_body(path: str, view: str = "") -> str:
    if view == "home" and os.path.basename(path) != os.path.basename(os.path.dirname(path)) + ".md":
        view = ""
    return _doc(path, view=view)[1]


# ---- Mac App 的书架：节目、单集和搜索的 JSON，认法和上面的网页一样（core/catalog），页面还是这个阅读页

_TRACK_NAME = core_layout.LEGACY_TRACK_DIRNAME   # 老名字，留给还按它比的调用方；认订阅目录用 core_layout.is_track_dir
SEARCH_LIMIT = 60


def _vault_rel(path: str) -> str:
    return os.path.relpath(os.path.realpath(path), os.path.realpath(core_vault.vault_root())).replace(os.sep, "/")


def _read_paths() -> set[str]:
    return core_readlog.read_paths()


def _show_row(path: str, rel: str, folder: core_catalog.Folder) -> dict:
    """书架上的一行：kind 是 catalog 认的种类（track / series / summit / other），count 是 _count_label，
    n 是 count 里的数（catalog.shelf_count），latest 是里面 .md 最新的修改时间。"""
    _n_md, latest = _count_md(path)
    row = {"rel": rel, "name": os.path.basename(path), "kind": folder.kind, "count": _count_label(folder),
           "latest": latest, "n": core_catalog.shelf_count(folder)}
    if folder.kind == "summit":
        # 会议日期（core/summit_dates.py）：{start, end, source, label, text}，不知道是 null；
        # source=sessions 是视频发布日期，text 写成「视频发布：…」
        row["eventDates"] = _event_info(path)
    return row


def _file_json(label: str, path: str) -> dict:
    return {"label": label, "url": _url(_rel(path))}


def _item_json(title: str, date: str, files: list[tuple[str, str]], read: set[str], show: str = "") -> dict:
    # 星标、稍后再读记在第一个文件的文件头里：一期节目是小结（没有小结的简讯是整理稿），同手机
    head = _file_head(files[0][1])
    later = core_notes.later_value(head)
    return {"id": _rel(files[0][1]), "title": title, "date": date, "show": show,
            "files": [_file_json(label, p) for label, p in files],
            "read": core_readlog.is_read((p for _, p in files), read, core_vault.vault_root()),
            "starred": core_notes.is_starred(head),
            # 稍后再读：later 是开关；laterAt 是文件头里记的加入时刻（ISO 带时差），写的是 true 的时候是空串
            "later": bool(later), "laterAt": later if later and later.lower() != "true" else ""}


def _file_head(path: str) -> str:
    """只读文件开头一小段（看文件头里的 starred、later；列表一次几千篇，不整篇读）。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(4096)
    except OSError:
        return ""


def _starred_file(path: str) -> bool:
    return core_notes.is_starred(_file_head(path))


def _clip_urls() -> set[str]:
    return {c["url"] for c in core_clips.load_clips(core_vault.vault_root()) if c.get("url")}


def _show_items(path: str, read: set[str], *, show: str = "", clip_urls: set[str] | None = None,
                by: str = "") -> list[dict]:
    """一个文件夹在 Mac App 上列的条目。归 core/catalog 认的文件夹：catalog 认出来的条目、再是散文档，
    顺序、标题、日期都按 catalog（行数就是书架上写的数）；未归档不在这里，见 _unfiled_items。
    订阅里的文章和散文档用剪藏一样的条目（标签、一句话、置顶、补摘要…，_clip_json），多带 origin、saved。
    by=clipped（订阅才有用）：按收录时刻重排。不归 catalog 认的目录：顶层的 .md 一篇一条，按日期。"""
    folder = _catalog(path)
    if folder is None:
        items = []
        for name in sorted(os.listdir(path), reverse=True):
            full = os.path.join(path, name)
            if name.endswith(".md") and not name.startswith(".") and os.path.isfile(full):
                title, date = _file_info(full)
                items.append(_item_json(title, date, [("正文", full)], read, show))
        items.sort(key=lambda i: i["date"], reverse=True)
        return items
    # 信息跟进的条目带原文链接：Mac App 上能「存进剪藏」（同手机）；已经存过的标 saved
    track = folder.kind == "track"
    if track and clip_urls is None:
        clip_urls = _clip_urls()
    feed = _is_feed_list(path, folder)
    name = _vault_rel(path)[len(core_vault.SPARK_DIRNAME) + 1:]
    clips = {_nfc(c["name"]): c for c in _feed_clips(name, folder)} if feed else {}
    items = []
    clip_of: dict[str, dict] = {}   # 条目 id → 它的剪藏列表项（按收录时间排时用）

    def article(rel: str) -> dict:
        c = clips[_nfc(rel)]
        item = _clip_json(c, name, read, show or os.path.basename(path), clip_urls)
        clip_of[item["id"]] = c
        return item

    for it in folder.items:
        if feed and it.kind == "article":
            item = article(it.files["article"])
        else:
            item = _item_json(it.title, it.date, _item_files(path, it), read, show)
            if track and it.url:
                item.update(origin=it.url, saved=it.url in clip_urls)
        items.append(item)
    for d in folder.docs:
        if feed:
            items.append(article(d.path))
        else:
            items.append(_item_json(d.title, d.date, [("正文", os.path.join(path, *d.path.split("/")))], read, show))
    if by == "clipped" and feed:
        items.sort(key=lambda i: core_clips.order_clipped(clip_of[i["id"]]) if i["id"] in clip_of
                   else doctime.sort_key("", i["date"]) + (i["id"],), reverse=True)
    return items


def _unfiled_items(path: str, read: set[str], show: str = "") -> list[dict]:
    """未归档（第 3 条）：notes/ speech/ transcripts/ 里处理记录没写到的文件，一篇一条。不算进书架上的数，
    /api/items 另放在 unfiled 里；星标、稍后再读、最新照样能看到它们。"""
    folder = _catalog(path)
    out = []
    for rel in folder.unfiled if folder is not None else []:
        full = os.path.join(path, *rel.split("/"))
        title, date = _file_info(full)
        out.append(_item_json(title, date, [(_SUB_LABELS.get(rel.split("/", 1)[0], "正文"), full)], read, show))
    return out


def _report_items(read: set[str]) -> list[dict]:
    items = []
    new_layout = _new_layout()
    for folder, dirs, names in os.walk(_reports_root()):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not d.endswith(".deck.assets")]
        for name in names:
            if name.endswith(".md") and not name.startswith("."):
                full = os.path.join(folder, name)
                show = "报告"
                if new_layout:   # 新布局：简报也在报告根里，show 记「简报」；来源材料副本不列
                    vrel = _vault_rel(full)
                    if core_search.is_source_copy(vrel):
                        continue
                    if output_layout.is_brief(vrel):
                        show = "简报"
                title, date = _file_info(full)
                date = date or time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(full)))
                items.append(_item_json(title, date, [("正文", full)], read, show))
    items.sort(key=lambda i: i["date"], reverse=True)
    return items


_CLIP_TEXT_CACHE: dict[str, tuple[tuple, tuple]] = {}   # 文件路径 → ((修改时间, 大小, 是论文), (占位, 缺补, 星标, 置顶, 旧写法, 能重写摘要))
_CLIP_TEXT_CACHE_LOCK = threading.Lock()


def _clip_text_flags(full: str, rel: str, paper: bool) -> tuple[bool, str, bool, bool, bool, bool, str, bool]:
    """一篇文章要整篇读才知道的几项：(占位剪藏, 缺补, 星标, 置顶, 旧写法, 能重写摘要, 视频, 缺摘要)。视频是 clip_video.state 的结果（不核对文件在不在，那一步在 _clip_json 做）。缺补是 clip_capture.fill_parts 的
    ""、"summary"、"translate"、"both"（正文太短、只是订阅源预告的不算缺摘要）。旧写法：信息文章没有文件头（加不了置顶、不能重写摘要）。按文件修改时间缓存，上千篇的订阅不用每次整篇读。
    旧写法的信息文章（「## 小结」「## 原文」）没有摘要一节：缺补只看有没有英文没译。
    缺摘要：文件里没有整行的「## 摘要」（clip_compose.lacks_summary，同手机 Clips.lacksSummary）：Mac 菜单这一项叫「写摘要」不叫「重写摘要」。
    能重写摘要：不是旧写法、不是占位剪藏，正文也不是太短或订阅源预告（clip_compose.summary_skip，同「重写摘要」任务的拦法）。"""
    try:
        st = os.stat(full)
    except OSError:
        return (False, "", False, False, False, False, "", False)
    key = (st.st_mtime_ns, st.st_size, paper)
    with _CLIP_TEXT_CACHE_LOCK:
        hit = _CLIP_TEXT_CACHE.get(full)
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(full, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        text = ""
    legacy = core_clips.is_feed_article(rel) and not core_track.is_clip_format(text)
    if legacy:
        fill = "translate" if text and core_track.wants_translation(text) else ""
    else:
        fill = clip_capture.fill_parts(text, paper=paper, feed=core_clips.is_feed_article(rel)) if text else ""
    stub = core_notes.is_stub(text)
    resummarize = bool(text) and not legacy and not stub and not clip_capture._summary_skip(rel, text)
    flags = (stub, fill, _front_flag(text, "starred"), _front_flag(text, "pinned"),
             legacy and not text.startswith("---\n"), resummarize, clip_video.state(text),
             bool(text) and not legacy and clip_compose.lacks_summary(text))
    with _CLIP_TEXT_CACHE_LOCK:
        _CLIP_TEXT_CACHE[full] = (key, flags)
    return flags


def _clip_json(c: dict, name: str, read: set[str], show: str = "", clip_urls: set[str] | None = None) -> dict:
    """一篇文章（剪藏、论文、订阅里的文章）的 Mac App 条目。c 是 core/clips.load_clips 的一项；
    订阅文章由 _feed_clips 给，标题、日期已经换成 core/catalog 的（c["date"]）。name 是文件夹（相对 Spark/）。"""
    feed = name not in CLIP_NAMES
    full = os.path.join(_root(), *name.split("/"), c["name"])
    rel = f"{core_vault.SPARK_DIRNAME}/{name}/{c['name']}"
    stub, fill, starred, pinned, legacy, resummarize, video, lacks = _clip_text_flags(full, rel, name == PAPERS_NAME)
    needs = bool(fill)
    # needs：缺摘要或者英文没译完，Mac App 上能一键补；fill：缺的是哪样（summary、translate、both），菜单项按它起名；
    # stub：占位剪藏（正文还没抓到，能补抓）
    # 信息文章的日期是发布那天（批量抓来的旧文章不能排成今天）；收录时刻另在 clippedAt，「按收录时间」排用它
    day = c.get("date", c["published"] or c["clipped"]) if feed else c["clipped"]
    item = dict(_item_json(c["title"], day, [("正文", full)], read, show or c["source"] or name),
                stub=stub, tags=c["tags"], published=c["published"], snippet=c["tldr"], needs=needs,
                # 发表、收录的时刻（ISO 带时差，老文件没有）：Mac App 按时间排同一天的先后
                publishedAt=c["published_at"], clippedAt=c["clipped_at"], starred=starred, pinned=pinned,
                # 能不能重写摘要（正文太短、只是订阅源预告、旧写法、占位剪藏的不能）：Mac App 按它显示「重写摘要」
                resummarize=resummarize)
    if fill:
        item["fill"] = fill
    if lacks:
        item["lacksSummary"] = True   # 文件里没有「## 摘要」：Mac 菜单叫「写摘要」（没有这个键按「有摘要」算）
    if c.get("has_note"):
        item["note"] = True   # 有备注：列表行出小图标（只在有的时候才有这个键）
    if video:
        # 视频：link 只有链接（菜单给「下载视频」）、pending 手机上点了待下载、have 已下载（文件不在了退回 link）
        vf = clip_video.info(clip_capture._read(full))["file"] if video == "have" else ""
        if video == "have" and not os.path.isfile(os.path.join(os.path.dirname(full), *vf.split("/"))):
            video = "link"
        item["video"] = video
    if legacy:
        item["legacy"] = True   # 旧写法（没有文件头）：不能置顶、不能重写摘要，Mac App 不给这两项
    if feed and c.get("paid"):
        item["paid"] = True   # 付费文章（只有前半篇）：折叠规则的 paid 条件按它认（core/organize_rules.annotate）
    if feed and re.match(r"https?://", c["url"] or ""):
        item["origin"] = c["url"]   # 原文链接：Mac App 上「存进剪藏」（同手机）
        item["saved"] = c["url"] in (clip_urls or set())
    return item


def _clip_items(read: set[str], by: str = "", name: str = CLIPS_NAME, *, show: str = "",
                clip_urls: set[str] | None = None) -> list[dict]:
    """剪藏式文件夹（剪藏、论文）的条目。by：clipped 按收录时间、published 按发表时间，不给按收录时间
    （core/clips.order_*，跟手机、Mac App 的排法一样）。show：条目的 show 字段（不给用来源站点）。
    订阅里的文章不走这里：哪些篇、先后按 core/catalog，见 _show_items。"""
    by = by or "clipped"
    order = core_clips.order_published if by == "published" else core_clips.order_clipped
    clips = sorted(core_clips.load_clips(core_vault.vault_root(), f"{core_vault.SPARK_DIRNAME}/{name}"), key=order, reverse=True)
    # Mac App 的剪藏列表跟手机一样能按标签筛、按发表日期排，标题下面显示一句话
    return [_clip_json(c, name, read, show, clip_urls) for c in clips]


def _jotting_items(read: set[str]) -> list[dict]:
    """随手记（Spark/笔记/）：按新建那天排进「最新」，加了星标的进「星标」（同手机）。"""
    folder = core_jottings.folder()
    out = []
    for j in core_jottings.list_all(core_vault.vault_root()):
        item = _item_json(j["title"], doctime.written_day(j["created"]).isoformat(),
                          [("正文", os.path.join(folder, j["name"]))], read, "随手记")
        item["snippet"] = j["excerpt"]
        out.append(item)
    return out


def _shows() -> list[dict]:
    """书架：归 core/catalog 认的节目、会议、订阅文件夹里上书架的那些（专题文件夹不上），按最近更新排。"""
    root = _root()
    out = []
    for rel, place, folder in _catalog_all():
        if place != "topic" and folder.visible:
            out.append(_show_row(os.path.join(root, *rel.split("/")), rel, folder))
    return sorted(out, key=lambda s: s["latest"], reverse=True)


def _all_items(read: set[str]) -> list[dict]:
    """随手记、剪藏、报告、复盘、节目单集、会议、信息（含未归档）：每篇一条（_item_json），不排序。"""
    items = _jotting_items(read) + _clip_items(read) + _clip_items(read, name=PAPERS_NAME) + _report_items(read)
    urls = _clip_urls()
    for s in _shows():
        full = os.path.join(_root(), s["rel"])
        items += _show_items(full, read, show=s["name"], clip_urls=urls) + _unfiled_items(full, read, s["name"])
    return items


def _later_key(item: dict) -> tuple:
    """「稍后再读」的排法：按加入的时刻从新到旧；文件头里只写了 true 的排在后面，按文件修改时间从新到旧。
    在不在稍后再读只看文件头，不看时钟。"""
    w = doctime.parse(item.get("laterAt") or "")
    if isinstance(w, datetime):
        return (1, w.timestamp(), item["id"])
    path = _resolve(item["id"]) or ""
    try:
        m = os.path.getmtime(path)
    except OSError:
        m = 0.0
    return (0, m, item["id"])


def _later_items(read: set[str]) -> list[dict]:
    """稍后再读：所有模块里文件头带 later 的，按加入时刻从新到旧。"""
    return sorted((i for i in _all_items(read) if i.get("later")), key=_later_key, reverse=True)


@app.route("/api/later")
def api_later():
    """稍后再读的列表：{items: [_item_json（带 later、laterAt；剪藏另有 stub 等）], count}。"""
    items = _later_items(_read_paths())
    return jsonify({"items": items, "count": len(items)})


@app.route("/api/library")
def api_library():
    return jsonify({"shows": _shows()})


@app.route("/api/items")
def api_items():
    """一个书架位置下的文章：latest、clips、reports，或 show=节目文件夹。
    命中折叠规则的行带 fold: {id, name}（core/organize_rules.annotate；只加字段，不改顺序，老客户端不认就不管）。"""
    resp = _api_items()
    data = resp.get_json(silent=True) if hasattr(resp, "get_json") else None
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        from core import organize_rules
        organize_rules.annotate(data["items"], _vault_root_for_rules())
        try:
            core_remarks.annotate_items(data["items"])
        except Exception:  # noqa: BLE001  备注图标取不到不影响列表
            pass
        resp.set_data(json.dumps(data, ensure_ascii=False))
    return resp


def _vault_root_for_rules() -> str:
    return core_vault.vault_root()


def _api_items():
    place = request.args.get("place") or "latest"
    read = _read_paths()
    if place in ("clips", "papers"):
        return jsonify({"items": _clip_items(read, request.args.get("sort") or "clipped",
                                             CLIPS_NAME if place == "clips" else PAPERS_NAME)})
    if place == "reports":
        return jsonify({"items": _report_items(read)})
    if place == "starred":
        # 书架的「星标」：随手记、剪藏、节目单集、会议、信息、报告里加了星标的，一起按日期排
        items = [i for i in _all_items(read) if i.get("starred")]
        return jsonify({"items": sorted(items, key=lambda i: i["date"], reverse=True)})
    if place == "later":
        return jsonify({"items": _later_items(read)})
    if place == "latest":
        items = _jotting_items(read) + _clip_items(read) + _clip_items(read, name=PAPERS_NAME) + _report_items(read)
        urls = _clip_urls()
        for s in _shows():
            full = os.path.join(_root(), s["rel"])
            items += _show_items(full, read, show=s["name"], clip_urls=urls) + _unfiled_items(full, read, s["name"])
        items = [i for i in items if i["date"]]
        return jsonify({"items": sorted(items, key=lambda i: i["date"], reverse=True)[:200]})
    path = _resolve(place)
    if not path or not os.path.isdir(path):
        abort(404)
    items = _show_items(path, read, by=request.args.get("sort") or "")
    home = os.path.join(path, os.path.basename(path) + ".md")
    # unfiled：未归档的文件（不算进 items 的行数，也就不算进书架上的数）；Mac App 现在不读它
    return jsonify({"items": items, "home": _url(_rel(path), is_dir=True) if os.path.isfile(home) else "",
                    "unfiled": _unfiled_items(path, read)})


def _search_kinds() -> dict[str, str]:
    """搜索结果的分类（补充裁定 6）：core/catalog 认出来的条目文件 → 按角色的分类名（catalog.ROLE_KINDS，
    {相对笔记库的路径: 单集小结 / 整理稿 / 文字记录 / 信息文章}）。不在这里的文件照旧用 core/search_index.kind_of。
    搜什么、搜到哪些文件不变，还是所有笔记（含 topics/ 和总览页）。"""
    spark = core_vault.SPARK_DIRNAME
    out: dict[str, str] = {}
    for rel, _place, folder in _catalog_all():
        for item in folder.items:
            for role, p in item.files.items():
                out.setdefault(_nfc(f"{spark}/{rel}/{p}"), core_catalog.ROLE_KINDS[role])
    return out


def _search_files():
    new_layout = _new_layout()
    tops = [_root()]
    if not _in(os.path.realpath(_reports_root()), _root()):   # 新布局的报告根在 Spark/ 里面，别走两遍
        tops.append(_reports_root())
    for top in tops:
        for folder, dirs, names in os.walk(top):
            dirs[:] = [d for d in dirs if not d.startswith(".")
                       and not core_layout.in_vault_dir(os.path.join(folder, d))]   # 保险箱不搜
            for name in names:
                if name.endswith(".md") and not name.startswith("."):
                    full = os.path.join(folder, name)
                    if new_layout and core_search.is_source_copy(_vault_rel(full)):
                        continue   # 报告文件夹里的来源材料副本不进检索（同 core/search_index）
                    yield full


@app.route("/api/search")
def api_search():
    """全文索引（core/search_index.py）：文件名 / 标题命中排前面，再按相关度，正文命中带一小段上下文。
    空格分开的几个词都要出现。索引还没建好（首次建、重建中）时退回逐个文件扫的老办法。
    返回结构同老办法：{items: [_item_json + snippet]}，最多 SEARCH_LIMIT 条。"""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"items": []})
    try:
        hits = core_search.search_docs(q, SEARCH_LIMIT)
    except core_search.IndexUnavailable:
        return jsonify({"items": _scan_search(q)})
    read = _read_paths()
    kinds = _search_kinds()
    items = []
    for h in hits:
        path = h["abs"]
        if not os.path.isfile(path):
            continue   # 刚删掉、索引还没跟上
        title, date = _file_info(path)
        kind = kinds.get(_nfc(_vault_rel(path))) or h["kind"]
        item = _item_json(title, date, [(kind, path)], read, kind)
        item["snippet"] = h["snippet"]
        items.append(item)
    return jsonify({"items": items})


def _scan_search(q: str) -> list[dict]:
    """老办法：逐个文件整篇读进来找子串（整个查询当一个词，不分大小写）。索引没建好时用。"""
    needle = q.lower()
    read = _read_paths()
    kinds = _search_kinds()
    titled, bodied = [], []
    for path in _search_files():
        name_hit = needle in os.path.basename(path).lower()
        if not name_hit and len(bodied) >= SEARCH_LIMIT:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        at = text.lower().find(needle)
        if not name_hit and at < 0:
            continue
        title, date = _file_info(path)
        snippet = re.sub(r"\s+", " ", text[max(0, at - 40):at + 100]).strip() if at >= 0 else ""
        vrel = _vault_rel(path)
        kind = kinds.get(_nfc(vrel)) or core_search.kind_of(vrel)
        item = _item_json(title, date, [(kind, path)], read, kind)
        item["snippet"] = snippet
        (titled if name_hit else bodied).append(item)
    return (titled + bodied)[:SEARCH_LIMIT]


@app.route("/static/<path:fname>")
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)



# ---------------------------------------------------------------- 高亮 / 摘录

class AnnotateError(Exception):
    pass


# 页面上的文字和 Markdown 源码之间差着格式符号：选中的 "foo bar" 在源码里可能是
# "foo **bar**"，也可能在软换行处断成两行（引用块里下一行还带 "> "）
# 写成字符类而不是 (?:\*\*|__|…|[*_`])*：后者里 ** 和 * 互相覆盖，遇到正文里一长串
# "********" 分隔线匹配失败时会指数级回溯，40 个星号就要几秒
# 批注号「[^note-3]」在页面上是个不带字的小气泡，也算格式符号（两种写法开头不同，不会互相覆盖、回溯）
_MARKUP = r"(?:[*_`~=]|\[\^note-\d+\])*"
_WS = r"(?:[ \t]+|[ \t]*\n[ \t]*(?:>[ \t]*)?)"
_NORM_STRIP_RE = re.compile(r"[\s*_`~=#>\[\]-]+")


def _selection_regex(text: str) -> re.Pattern:
    parts: list[str] = []
    for ch in text.strip():
        if ch.isspace():
            if parts and parts[-1] != _WS:
                parts.append(_WS)
        else:
            parts.append(re.escape(ch))
    return re.compile(_MARKUP.join(parts))


def _norm(s: str) -> str:
    return _NORM_STRIP_RE.sub("", s)


def _common_suffix(a: str, b: str) -> int:
    n = 0
    while n < len(a) and n < len(b) and a[-1 - n] == b[-1 - n]:
        n += 1
    return n


def _find_span(body: str, text: str, before: str) -> tuple[int, int]:
    """在正文源码里找到选中的那一段。同样的文字出现好几次时，按选区前面的文字挑最像的。
    选区两头的「=」和空白先去掉（同手机）；整个落在已有划线里的照样返回，由 _highlight 决定不改文件。"""
    text = core_notes.trim_selection(text)
    if not text:
        raise AnnotateError("选中的只有等号或空白，没有可以高亮的字")
    if "\n" in text.strip():
        raise AnnotateError("选中的文字跨了段落，高亮只能在一段里面")
    matches = list(_selection_regex(text).finditer(body))
    if not matches:
        raise AnnotateError("这段跨了链接或特殊格式，在原文里对不上，没法高亮")
    # 代码块 / 行内代码里 ==…== 不会渲染成高亮，只会把代码改坏
    code = _code_ranges(body)
    outside = [m for m in matches if not any(a < m.end() and m.start() < b for a, b in code)]
    if not outside:
        raise AnnotateError("代码里的文字不能高亮（Markdown 在代码里不认 ==…==）")
    matches = outside
    ctx = _norm(before)[-60:]
    best = max(matches, key=lambda m: _common_suffix(_norm(body[max(0, m.start() - 400):m.start()]), ctx))
    a, b = best.start(), best.end()
    # 选区正好从加粗 / 代码的第一个字开始（或到最后一个字结束）时，旁边的格式符号没包进来，
    # 往外扩一格把它带上
    for t in ("**", "__", "~~", "`"):
        if _unbalanced(body[a:b], t):
            if body[max(0, a - len(t)):a] == t:
                a -= len(t)
            elif body[b:b + len(t)] == t:
                b += len(t)
    span = body[a:b]
    if core_notes.in_mark(body, a, b):
        return a, b
    # 和已有划线重叠或紧挨着：照旧不划（手机上是并成一处）
    if any(s <= b and a <= e for s, e, _, _ in core_notes.mark_spans(body)):
        raise AnnotateError("这段已经高亮过了（或者和已有的高亮重叠）")
    # 外面紧挨着一个「=」：划的时候往外扩（core_notes.grow_selection）；扩不了才报
    if core_notes.grow_selection(body, a, b) is None:
        raise AnnotateError("选区紧挨着等号，没法往外扩（等号在行首、行尾，或者连着两个以上）；换个起止点再试")
    if any(_unbalanced(span, t) for t in ("**", "__", "~~", "`", "*")):
        raise AnnotateError("选区只包住了半个格式（比如加粗的一半），换个起止点再试")
    return a, b


_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,}).*?\n(?:.*?\n)*?[ \t]{0,3}\1[ \t]*$", re.M)
_INLINE_CODE_RE = re.compile(r"(`+)[^`\n]+?\1")


def _code_ranges(body: str) -> list[tuple[int, int]]:
    """正文源码里围栏代码块和行内代码的区间。"""
    ranges = [(m.start(), m.end()) for m in _FENCE_RE.finditer(body)]
    for m in _INLINE_CODE_RE.finditer(body):
        if not any(a <= m.start() < b for a, b in ranges):
            ranges.append((m.start(), m.end()))
    return ranges


def _unbalanced(span: str, token: str) -> bool:
    if token in ("`", "*"):
        span = span.replace("**", "").replace("__", "").replace("~~", "")
    return span.count(token) % 2 == 1


def _read_utf8(path: str) -> str:
    """要改写的文件必须是合法 UTF-8：按 errors="replace" 读进来再写回去会把原文里
    坏掉的字节换成 �，所以这里不这么干，直接告诉用户没法在网页里改。"""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError:
        raise AnnotateError("这个文件里有不是 UTF-8 的字节，没法在网页里高亮或摘录；在 Obsidian 里另存为 UTF-8 后再试") from None


def _read_checked(path: str, mtime: str) -> tuple[str, str, int]:
    """读文件，核对页面打开时的修改时间。返回 (全文, 正文, 正文在全文里的起点)。"""
    if mtime and _mtime(path) != str(mtime):
        raise AnnotateError("这篇在别处改过了（比如 Obsidian 里），刷新页面后再试")
    text = _read_utf8(path)
    m = _FRONTMATTER_RE.match(text)
    start = m.end() if m else 0
    return text, text[start:], start


def _highlight(path: str, mtime: str, text: str, before: str) -> str:
    """给选中的文字加 ==...==，返回加了高亮的那段源码（摘录时照原样引用）。"""
    full, body, off = _read_checked(path, mtime)
    a, b = _find_span(body, text, before)
    sec = body.find(core_vault.HIGHLIGHTS_HEADING + "\n")
    if sec >= 0 and a > sec:
        raise AnnotateError("这里是高亮汇总；要取消某条，到原文里点那处高亮")
    span = body[a:b]
    if core_notes.in_mark(body, a, b):
        return span   # 已经整个划过了：文件不动
    new_body = core_notes.add_mark(body, a, b)
    if new_body is None:
        raise AnnotateError("这段没法高亮，换个起止点再试")
    grown = core_notes.grow_selection(body, a, b)
    if grown:
        span = body[grown[0]:grown[1]]   # 往外扩过的话，汇总里记扩好的那段
    atomic.write_text(path, full[:off] + new_body)
    _record_highlight(path, span)
    return span


# ---- 汇总到这一期的笔记（notes/ 里）

_KIND_LABELS = {"speech_relative_path": "整理稿", "relative_path": "文字记录"}


def _episode_note(path: str) -> tuple[str, str] | None:
    """path 是某一期的笔记 / 整理稿 / 文字记录时，返回 (这一期笔记的路径, 来源说明)。
    来源说明：笔记自己是空串，其它是「整理稿」「文字记录」。靠节目文件夹里的 .manifest.json 认。"""
    real = os.path.realpath(path)
    if _in(real, _reports_root()) and real.endswith(".md"):
        return real, ""   # 笔记洞察的报告：汇总在报告自己末尾
    root = os.path.realpath(_root())
    d = os.path.dirname(real)
    while d.startswith(root + os.sep):
        if os.path.isfile(core_manifest.path(d)):
            try:
                rows = core_manifest.load(d)["entries"]
            except core_manifest.ManifestCorrupt:
                return None
            for row in rows.values():
                note = row.get("note_relative_path") if isinstance(row, dict) else None
                if not note:
                    continue
                note_path = os.path.realpath(os.path.join(d, note))
                # manifest 和笔记一起放在会同步的库里，谁都能改；记的路径必须还在库内，
                # 不然一次高亮就能往库外任意文件末尾追加内容
                if not os.path.isfile(note_path) or not _in(note_path, root):
                    continue
                if note_path == real:
                    return note_path, ""
                for key, label in _KIND_LABELS.items():
                    other = row.get(key)
                    if other and os.path.realpath(os.path.join(d, other)) == real:
                        return note_path, label
            return None
        d = os.path.dirname(d)
    return None


def _flat(span: str) -> str:
    """高亮源码压成一行：软换行、引用块的 "> " 都去掉。"""
    return re.sub(r"[ \t]*\n[ \t]*(?:>[ \t]*)?", " ", span).strip()


def _section_bounds(text: str) -> tuple[int, int] | None:
    """「我的高亮」一节在全文里的起止（不含末尾空行）。"""
    m = core_vault.HIGHLIGHTS_SECTION_RE.search(text)
    return (m.start(), m.start() + len(m.group(0).rstrip())) if m else None


def _add_summary_line(note: str, line: str) -> None:
    text = _read_utf8(note)
    bounds = _section_bounds(text)
    if bounds:
        a, b = bounds
        if line in text[a:b].splitlines():
            return
        text = text[:b] + "\n" + line + text[b:]
    else:
        text = text.rstrip("\n") + f"\n\n{core_vault.HIGHLIGHTS_HEADING}\n\n{line}\n"
    atomic.write_text(note, text)


def _remove_summary_line(note: str, match) -> bool:
    """删掉汇总里第一条 match(行) 为真的；删空了标题一起去掉。"""
    full = _read_utf8(note)
    bounds = _section_bounds(full)
    if not bounds:
        return False
    a, b = bounds
    lines = full[a:b].split("\n")
    for i, ln in enumerate(lines):
        if ln.startswith("- ") and match(ln):
            del lines[i]
            break
    else:
        return False
    if any(ln.startswith("- ") for ln in lines):
        full = full[:a] + "\n".join(lines) + full[b:]
    else:
        full = full[:a].rstrip("\n") + "\n" + full[b:].lstrip("\n")
    atomic.write_text(note, full)
    return True


def _record_highlight(path: str, span: str) -> None:
    hit = _episode_note(path)
    if not hit:
        return
    note, label = hit
    if not label and not _in(note, _reports_root()):
        return   # 小结自己里的划线：重新生成时由 core.annotations.carry_over 原处接回去，不用再记一份
    line = f"- {_flat(span)}"
    if label:
        link = os.path.relpath(path, os.path.dirname(note)).replace(os.sep, "/")
        line += f"（[{label}](<{link}>)）"
    _add_summary_line(note, line)


_SOURCE_SUFFIX_RE = re.compile(r"（\[[^\]]*\]\(<[^>]*>\)）$")


def _forget_highlight(path: str, text: str) -> None:
    hit = _episode_note(path)
    if not hit:
        return
    want = _norm(text)
    _remove_summary_line(hit[0], lambda ln: not _DECK_LINE_RE.match(ln)
                         and _norm(_SOURCE_SUFFIX_RE.sub("", ln[2:])) == want)


# ---- 演示上的高亮：记在对应报告的汇总里

_DECK_LINE_RE = re.compile(r"^- (.*)（\[演示第 (\d+) 页\]\(<[^>]*>\)）$")


def _deck_report(deck_rel: str) -> tuple[str, str]:
    """(演示文件, 对应报告)。演示和报告同名：x.deck.html ↔ x.md。"""
    deck = _resolve(deck_rel)
    if not deck or not deck.endswith(".deck.html") or not os.path.isfile(deck) \
            or not _in(deck, _reports_root()):
        raise AnnotateError("找不到这份演示")
    report = deck[:-len(".deck.html")] + ".md"
    if not os.path.isfile(report):
        raise AnnotateError("找不到这份演示对应的报告（同名 .md），高亮没地方存")
    return deck, report


def _deck_highlights(report: str) -> list[dict]:
    text = _read_utf8(report)
    bounds = _section_bounds(text)
    if not bounds:
        return []
    out = []
    for ln in text[bounds[0]:bounds[1]].split("\n"):
        m = _DECK_LINE_RE.match(ln)
        if m:
            out.append({"slide": int(m.group(2)), "text": m.group(1)})
    return out


def _deck_page(rel: str):
    return _deck_page_at(f"{REPORTS}/{rel}")


def _deck_page_at(internal: str):
    """演示页：internal 是内部路径（老布局 "@r/x.deck.html"，新布局 "报告/洞察分析/x.deck.html"）。"""
    try:
        deck, _report = _deck_report(internal)
    except AnnotateError:
        abort(404)
    page = _read_utf8(deck)
    sr = request.script_root
    inject = (f'<link rel="stylesheet" href="{sr}/static/deck-annotate.css" />'
              f'<script src="{sr}/static/deck-annotate.js" data-api="{sr}/api" '
              f'data-deck="{html.escape(_rel(deck))}" data-report="{html.escape(_url(_rel(_report)))}"></script>')
    i = page.lower().rfind("</body>")
    page = page[:i] + inject + page[i:] if i >= 0 else page + inject
    return page, 200, {"Content-Type": "text/html; charset=utf-8"}


_MARK_RE = core_notes.MARK_TEXT_RE   # 划线的写法只在 core/annotations.py 定义


def _unhighlight(path: str, mtime: str, text: str, nth: int) -> None:
    full, body, off = _read_checked(path, mtime)
    want = _norm(text)
    hits = [m for m in _MARK_RE.finditer(body) if _norm(m.group(1)) == want]
    if not hits:
        raise AnnotateError("在原文里找不到这处高亮，刷新页面后再试")
    m = hits[min(max(nth, 0), len(hits) - 1)]
    atomic.write_text(path, full[:off + m.start()] + m.group(1) + full[off + m.end():])
    _forget_highlight(path, m.group(1))


def _doc_title(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        m = re.search(r"^# (.+)$", _split_frontmatter(f.read())[1], re.M)
    return m.group(1).strip() if m else os.path.basename(path)[:-3]


_EXCERPTS_HEAD = "# 摘录\n\n读的时候摘下来的段落，新的在上面。每条带出处，点链接回到原文。\n"


def _add_excerpt(path: str, quote: str, thought: str) -> str:
    rel = _rel(path)
    title = _doc_title(path)
    if rel.startswith(REPORTS + "/"):
        # 笔记洞察的报告：目录在 Spark/ 之外（默认是库根下的 output/），链接要按库根算
        real = os.path.realpath(path)
        vault_root = os.path.realpath(core_vault.vault_root())
        if _in(real, vault_root):
            target = os.path.relpath(real, vault_root).replace(os.sep, "/")[:-3]
        else:
            target = os.path.basename(real)[:-3]   # 库外的报告只能按文件名让 Obsidian 自己找
        label = f"报告 · {title}"
    else:
        show = _top_label(rel) if "/" in rel else ""
        label = f"{show} · {title}" if show and show != title else title
        target = f"{core_vault.SPARK_DIRNAME}/{rel[:-3]}"
    lines = [ln.rstrip() for ln in quote.strip().splitlines()]
    quoted = "\n".join(f"> {ln}" if ln else ">" for ln in lines)
    entry = (f"## {time.strftime('%Y-%m-%d %H:%M')} · {title}\n\n{quoted}\n\n"
             f"出处：[[{target}|{label.replace('|', '｜').replace(']', '］')}]]\n")
    if thought.strip():
        entry += f"\n想法：{thought.strip()}\n"
    out = os.path.join(_root(), EXCERPTS_NAME)
    existing = ""
    if os.path.isfile(out):
        existing = _read_utf8(out)
    if not existing.strip():
        existing = _EXCERPTS_HEAD
    i = existing.find("\n## ")
    new = (existing[:i + 1] + entry + "\n" + existing[i + 1:]) if i >= 0 else existing.rstrip("\n") + "\n\n" + entry
    atomic.write_text(out, new)
    return EXCERPTS_NAME


def _annotate_target(data: dict) -> str:
    path = _resolve(str(data.get("path") or ""))
    if not path or not path.endswith(".md") or not os.path.isfile(path):
        raise AnnotateError("找不到这个文件")
    return path


def _retitled(text: str, title: str) -> str:
    """改标题：文件头的 title 和第一行「# 标题」。实现在 core/agent_ops/files.retitled（智能体的 edit_front 用同一个）。"""
    from core.agent_ops import files as agent_files
    return agent_files.retitled(text, title)


def _retitle_ok(path: str) -> bool:
    """能改名、能删的：文章（剪藏、论文、信息文章）和复盘（同手机 DocEdit.editable）。"""
    rel = _vault_rel(path)
    return core_clips.is_article_path(rel) or (output_layout.report_kind(rel) == "review" and rel.endswith(".md"))


# ---- 读后感、批注、星标置顶、撤销：都改剪藏自己的文件，写法跟手机 DocEdit 一样，两边看到的是同一份

# 读后感、批注的写法在 core/annotations.py（手机 DocEdit 同一套）
_reflection_range = core_notes.reflection_range
_reflection = core_notes.reflection
_with_reflection = core_notes.with_reflection


def _reflection_card(text: str, here_dir: str, can_draft: bool = False) -> str:
    """文末的读后感卡：写了的显示出来、能改，没写的给一个写的地方（同手机）。"""
    shown = _md(_WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text)) if text else ""
    body = (f'<div class="refl-body">{shown}</div>' if text
            else '<p class="refl-empty">读完有什么想法，写在这里。存在这篇文件里，Obsidian 里也看得到。</p>')
    label = "改读后感" if text else "写读后感"
    draft = ' data-draft="1"' if can_draft else ""
    return (f'<section class="reflection" aria-labelledby="refl-h" data-raw="{html.escape(text)}"{draft}>'
            f'<h2 id="refl-h">读后感</h2>{body}'
            f'<div class="refl-row"><button type="button" class="refl-edit">{label}</button>'
            f'<a class="refl-notes" href="{request.script_root}/notes">读书笔记</a></div></section>')


def _one_line(s: str) -> str:
    """脚注只能写一行：换行换成空格。"""
    return re.sub(r"\s*\n\s*", " ", s.strip())


def _annotated(path: str, mtime: str, data: dict, note: str) -> str:
    """给选中的字（或点中的那处划线）加批注：划上、后面跟脚注号，文末写批注。返回新的全文。"""
    full, body, off = _read_checked(path, mtime)
    note = _one_line(note)
    if not note or len(note) > 2000:
        raise AnnotateError("批注不能是空的，也不能太长")
    text = str(data.get("text") or "")
    if not text.strip() or len(text) > MAX_SELECTION_CHARS:
        raise AnnotateError("选中的文字是空的，或者太长了")
    defs_at = _NOTE_DEF_RE.search(body)
    limit = defs_at.start() if defs_at else len(body)
    r = _reflection_range(body)
    if r:
        limit = min(limit, r[0])
    if "nth" in data:   # 点中的已有划线
        want = _norm(text)
        hits = [m for m in _MARK_RE.finditer(body, 0, limit) if _norm(m.group(1)) == want]
        if not hits:
            raise AnnotateError("在原文里找不到这处划线，刷新页面后再试")
        try:
            m = hits[min(max(int(data.get("nth") or 0), 0), len(hits) - 1)]
        except (TypeError, ValueError):
            raise AnnotateError("nth 要是数字") from None
        a, b = m.start(), m.end()
    else:
        text = core_notes.trim_selection(text) or text   # 两头的「=」和空白去掉（同手机）
        if "\n" in text.strip():
            raise AnnotateError("选中的文字跨了段落，批注只能在一段里面")
        code = _code_ranges(body)
        matches = [m for m in _selection_regex(text).finditer(body, 0, limit)
                   if not any(x < m.end() and m.start() < y for x, y in code)]
        if not matches:
            raise AnnotateError("这段跨了链接或特殊格式，在原文里对不上，没法批注")
        ctx = _norm(str(data.get("before") or ""))[-60:]
        best = max(matches, key=lambda m: _common_suffix(_norm(body[max(0, m.start() - 400):m.start()]), ctx))
        a, b = best.start(), best.end()
        for t in ("**", "__", "~~", "`"):
            if _unbalanced(body[a:b], t):
                if body[max(0, a - len(t)):a] == t:
                    a -= len(t)
                elif body[b:b + len(t)] == t:
                    b += len(t)
        # 选中范围碰到（重叠或紧挨着）的已有划线整段并进来；外面紧挨着一个「=」就往外扩，扩不了才报
        grown = core_notes.grow_selection(body, a, b)
        if grown is None:
            raise AnnotateError("选区紧挨着等号，没法往外扩（等号在行首、行尾，或者连着两个以上）；换个起止点再试")
        a, b = grown
        if any(_unbalanced(body[a:b], t) for t in ("**", "__", "~~", "`", "*")):
            raise AnnotateError("选区只包住了半个格式（比如加粗的一半），换个起止点再试")
    span = body[a:b]
    if "[^note-" in span:
        raise AnnotateError("这段里已经有别的批注了，换一段，或者先删掉那条批注")
    # 已经跟着的批注号留在新批注号前面
    keep = re.match(r"(?:\[\^note-\d+\])*", body[b:]).group(0)
    nid = max(_note_defs(full), default=0) + 1
    inner = span.replace("==", "")
    new_body = body[:a] + f"=={inner}==" + keep + f"[^note-{nid}]" + body[b + len(keep):]
    out = (full[:off] + new_body).rstrip("\n") + "\n"
    if not _note_defs(out):
        out += "\n"
    return out + f"[^note-{nid}]: {note}\n"


def _renoted(text: str, nid: int, note: str) -> str:
    note = _one_line(note)
    if not note or len(note) > 2000:
        raise AnnotateError("批注不能是空的，也不能太长")
    out, n = re.subn(rf"^\[\^note-{nid}\]:.*$", lambda _m: f"[^note-{nid}]: {note}", text, count=1, flags=re.M)
    if not n:
        raise AnnotateError("找不到这条批注，刷新页面后再试")
    return out


def _unnoted(text: str, nid: int) -> str:
    """删一条批注：脚注号和文末那行去掉，划线留着。"""
    out = re.sub(rf"^\[\^note-{nid}\]:.*\n?", "", text, flags=re.M).replace(f"[^note-{nid}]", "")
    return out.strip("\n") + "\n"


def _set_front(text: str, key: str, value: str | None) -> str:
    """改文件头里的一项，value 为 None 就去掉（同手机 DocEdit.setting）。"""
    lines = text.split("\n")
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise AnnotateError("这篇没有文件头，加不了")
    end = lines.index("---", 1)
    head = lines[1:end]
    at = next((i for i, ln in enumerate(head) if ln.startswith(f"{key}:")), len(head))
    head = [ln for ln in head if not ln.startswith(f"{key}:")]
    if value is not None:
        head.insert(min(at, len(head)), f"{key}: {value}")
    return "\n".join(["---"] + head + lines[end:])


def _front_flag(text: str, key: str) -> bool:
    m = _FRONTMATTER_RE.match(text)
    return bool(m and re.search(rf"^{key}:[ \t]*true[ \t]*$", m.group(1), re.M))


# 最近一次改动前的全文，「撤销」用（同手机划线后底下留几秒的撤销）。只记剪藏，只认改完后没再动过的
_LAST_EDIT: dict[str, tuple[str, str]] = {}
_LAST_EDIT_LOCK = threading.Lock()
_LAST_EDIT_MAX = 64


def _changed(kind: str = "edit", source: str = "reader_edit") -> None:
    """阅读页写了笔记库：发「笔记库变了」（core/vault_events，只入队）。edit 只排同步；发不出去不影响保存。"""
    try:
        from core import vault_events
        vault_events.notify(source, kind)
    except Exception:  # noqa: BLE001
        pass


def _write_edit(path: str, before: str, after: str) -> None:
    atomic.write_text(path, after)
    _remember_edit(path, before)


def _remember_edit(path: str, before: str) -> None:
    if core_notes.annotatable(_vault_rel(path)):
        with _LAST_EDIT_LOCK:
            _LAST_EDIT.pop(path, None)
            _LAST_EDIT[path] = (before, _mtime(path))
            while len(_LAST_EDIT) > _LAST_EDIT_MAX:
                _LAST_EDIT.pop(next(iter(_LAST_EDIT)))


def _clip_target(data: dict) -> str:
    path = _annotate_target(data)
    if not core_clips.is_article_path(_vault_rel(path)):
        raise AnnotateError("只有文章（剪藏、论文、信息）能这样改")
    return path


def _note_target(data: dict) -> str:
    """能批注、写读后感、撤销的：规则在 core/annotations.annotatable，剪藏、整理稿、会议资料、报告都算。"""
    path = _annotate_target(data)
    if not core_notes.annotatable(_vault_rel(path)):
        raise AnnotateError("这个文件不能做笔记")
    return path


def _edited(path: str, data: dict):
    return jsonify({"ok": True, "mtime": _mtime(path), "html": _render_body(path, str(data.get("view") or ""))})


@app.route("/api/note", methods=["POST"])
def api_note():
    """批注：新加（选中的字或点中的划线）、改（id + note）、删（id + remove）。"""
    data = request.get_json(silent=True) or {}
    note = str(data.get("note") or "")
    try:
        path = _note_target(data)
        with core_clips.DOC_LOCK:   # 重读到写回之间不让别的写（手机交来的存、存进本文、补摘要翻译）插进来
            mtime = str(data.get("mtime") or "")
            if data.get("id") is not None:
                try:
                    nid = int(data["id"])
                except (TypeError, ValueError):
                    raise AnnotateError("id 要是数字") from None
                full, _, _ = _read_checked(path, mtime)
                new = _unnoted(full, nid) if data.get("remove") else _renoted(full, nid, note)
            else:
                full, _, _ = _read_checked(path, mtime)
                new = _annotated(path, mtime, data, note)
            _write_edit(path, full, new)
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    _changed()
    return _edited(path, data)


@app.route("/api/reflection", methods=["POST"])
def api_reflection():
    data = request.get_json(silent=True) or {}
    body = str(data.get("text") or "")
    try:
        path = _note_target(data)
        if len(body) > 20000:
            raise AnnotateError("读后感太长了")
        with core_clips.DOC_LOCK:   # 重读到写回之间不让别的写（手机交来的存、存进本文、补摘要翻译）插进来
            full, _, _ = _read_checked(path, str(data.get("mtime") or ""))
            _write_edit(path, full, _with_reflection(full, body.replace("\r\n", "\n")))
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    _changed()
    return _edited(path, data)


# spark.py 填上：数一下各模块在跑的任务。本机 Ollama 一次只跑一件事，有任务在跑时不起草
busy_jobs = None
_DRAFT_LOCK = threading.Lock()


def _draft_source(text: str) -> str:
    """给模型看的材料：标题、一句话摘要、按顺序的划线和批注（同手机 draftSource）。"""
    fm = core_clips.frontmatter(text)
    n = _reading_note(text)
    lines = [f"文章：{fm.get('title') or ''}"]
    if fm.get("tldr"):
        lines.append(f"摘要：{fm['tldr']}")
    lines.append("")
    for i, it in enumerate(n["items"], 1):
        lines.append(f"划线{i}：{_plain_inline(it['mark'])}")
        lines += [f"  我的批注：{t}" for t in it["notes"]]
    lines += [f"我的批注：{t}" for t in n["loose"]]
    return "\n".join(lines) if n["items"] or n["loose"] else ""


def _draft_prompt(source: str) -> str:
    return (
        "下面是我读一篇文章时划的重点和写的批注。请替我起草读后感：只写我关注的点，每一点直接说内容本身。\n"
        "- 1 到 3 点，每点一两句，合起来不超过 150 字；一段话，不要标题、不要分点符号。\n"
        "- 关注点从划线和批注里来；批注里我自己的判断要保留原意。\n"
        "- 不要写「我学到了」「让我意识到」「我觉得」「我的感想是」「这篇文章」「作者认为」这类引导语和感想，"
        "也不要总结、评价或夸文章。\n"
        "- 只根据下面的内容，不要编造文章里没有的观点和数字。\n\n" + source)


def _draft_model():
    """(backend, 调模型的函数)；没配好模型时 (None, None)。"""
    from core import llm as core_llm, llm_config
    try:
        cfg = llm_config.resolve({}, default_backend="api")
    except llm_config.ConfigError:
        return None, None

    def ask(prompt):
        return core_llm.complete(prompt, cfg["backend"], api_key=cfg["api_key"], model=cfg["model"],
                                 api_base=cfg["api_base"], max_tokens=600, timeout=120)
    return cfg["backend"], ask


@app.route("/api/reflection/draft", methods=["POST"])
def api_reflection_draft():
    """让模型按划线和批注起草读后感：只返回草稿，不写文件，存不存由人决定（同手机）。"""
    from core import llm as core_llm
    data = request.get_json(silent=True) or {}
    try:
        path = _note_target(data)
        source = _draft_source(_read_utf8(path))
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"读文件失败：{e}"}), 500
    if not source:
        return jsonify({"error": "这篇还没有划线和批注，没东西可起草"}), 400
    backend, ask = _draft_model()
    if not ask:
        return jsonify({"error": "没配好模型，在设置里填好模型再起草"}), 400
    if backend == "ollama" and busy_jobs and busy_jobs():
        return jsonify({"error": "本机模型正在跑别的任务，等它跑完再起草"}), 409
    from core import llm_gate
    _, default_base = llm_gate.default_target()
    held = llm_gate.try_hold_for(backend or "", default_base)
    if held is None:
        return jsonify({"error": llm_gate.BUSY_MESSAGE}), 409
    if not _DRAFT_LOCK.acquire(blocking=False):
        held.__exit__(None, None, None)
        return jsonify({"error": "正在起草另一篇，等一下再试"}), 409
    try:
        with held:
            out = ask(_draft_prompt(source))
    except core_llm.LLMError as e:
        return jsonify({"error": f"没起草成：{e}"}), 502
    finally:
        _DRAFT_LOCK.release()
    return jsonify({"text": (out or "").strip()})


def _episode_target(path: str) -> str:
    """一期节目、会议议题的星标和稍后再读记在哪份稿子上：这一期的第一份（有小结记在小结上，没有小结的简讯记在整理稿上，
    同 _item_json 的 files[0]）。不是单集里的稿子就是它自己。"""
    real = os.path.realpath(path)
    folder = os.path.dirname(real)
    if os.path.basename(folder) not in ("notes", "speech", "transcripts"):
        return path
    show = os.path.dirname(folder)
    found = _catalog(show)   # 哪些文件是同一期按 core/catalog
    for item in found.items if found is not None else []:
        files = _item_files(show, item)
        if any(os.path.realpath(p) == real for _, p in files):
            return files[0][1]
    return path


@app.route("/api/flag", methods=["POST"])
def api_flag():
    """星标、置顶、稍后再读：文件头里的 starred: true / pinned: true / later: <加入的时刻>（同手机）。
    星标、稍后再读能做笔记的文件都能加（没有文件头的补一段）；置顶只有文章（剪藏、论文、信息文章）有。
    稍后再读交来一期节目里的哪份稿子都行，写在这一期该记的那份上（_episode_target），返回里的 path 是实际写的那份。"""
    data = request.get_json(silent=True) or {}
    key = str(data.get("key") or "")
    on = bool(data.get("on"))
    try:
        if key not in ("starred", "pinned", "later"):
            raise AnnotateError("只能加星标、置顶或稍后再读")
        path = _clip_target(data) if key == "pinned" else _note_target(data)
        if key == "later":
            path = _episode_target(path)
        with core_clips.DOC_LOCK:
            full = _read_utf8(path)
            if key == "starred":
                new = core_notes.with_star(full, on)
            elif key == "later":
                new = core_notes.with_later(full, on)
            else:
                new = _set_front(full, key, "true" if on else None)
            if key != "later" or new != full:   # 已经在稍后再读里再加一次、本来就不在的移出：文件不动
                atomic.write_text(path, new)
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    if new != full:
        _changed()
    out = {"ok": True, "mtime": _mtime(path), key: on}
    if key == "later":
        value = core_notes.later_value(_file_head(path))
        out.update(path=_rel(path), laterAt=value if value.lower() != "true" else "")
    return jsonify(out)


@app.route("/api/undo", methods=["POST"])
def api_undo():
    data = request.get_json(silent=True) or {}
    try:
        path = _note_target(data)
        with core_clips.DOC_LOCK:   # 锁序与 _write_edit / api_highlight 一致：先 DOC_LOCK 再 _LAST_EDIT_LOCK
            with _LAST_EDIT_LOCK:
                before, mtime = _LAST_EDIT.get(path, ("", ""))
                if not mtime or _mtime(path) != mtime:
                    raise AnnotateError("没有能撤销的改动（或者这篇后来又改过了）")
                atomic.write_text(path, before)
                del _LAST_EDIT[path]
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    _changed()
    return _edited(path, data)


# ---- 读书笔记：每篇的划线、批注、读后感按「一篇一篇笔记」摆出来（同手机「复盘 → 笔记」）。
# 全库能做笔记的文件都算（core/annotations.annotated_docs），剪藏、整理稿、会议资料、报告一起排

_reading_note = core_notes.reading_note
_plain_inline = core_notes.plain_inline

_DRAFT_KINDS = {"speech": "整理稿", "transcripts": "文字记录", "notes": "小结"}


def _top_label(rel: str) -> str:
    """相对 Spark/ 的路径 → 出处里写的「节目」：新布局的 会议/X、播客/Y 写 X、Y；其余（含老布局、信息、剪藏）写第一段。"""
    return _spark_show(rel.split("/"))


def _spark_show(parts: list[str]) -> str:
    rel = "/".join(parts)
    if core_layout.layer_of(rel) in ("summit", "series"):
        return core_layout.show_label(rel) or parts[0]
    return parts[0]


def _note_origin(rel: str, text: str) -> tuple[str, str, str]:
    """(标题, 出处, 原文网址)。剪藏用文件头；节目、会议的稿子写成「节目名・整理稿」。"""
    fm = dict(_split_frontmatter(text)[0])
    h1 = re.search(r"^# +(.+)$", text, re.M)
    title = str(fm.get("title") or (h1.group(1).strip() if h1 else "") or os.path.basename(rel)[:-3])
    url = str(fm.get("url") or fm.get("source_url") or "")
    parts = rel.split("/")
    if core_clips.is_article_path(rel):   # 剪藏、论文、信息文章（出处没写就用文件夹名：剪藏、论文、订阅名）
        return title, str(fm.get("source") or core_clips.kind_name(core_clips.article_folder(rel))), url
    if core_jottings.is_path(rel):
        return title, "随手记", url
    if parts[0] == core_vault.REPORTS_DIRNAME or output_layout.is_reports_path(rel):   # output/… 或 Spark/报告/…
        return title, {"review": "复盘", "brief": "简报"}.get(output_layout.report_kind(rel), "报告"), url
    kind = next((label for d, label in _DRAFT_KINDS.items() if d in parts[1:-1]), "")
    show = _spark_show(parts[1:]) if len(parts) > 2 else ""
    return title, "・".join(x for x in (show, kind) if x), url


def _note_page_url(rel: str) -> str:
    if rel.startswith(core_vault.REPORTS_DIRNAME + "/"):
        return _url(REPORTS + rel[len(core_vault.REPORTS_DIRNAME):])
    return _url(rel.split("/", 1)[1])


def _reflection_url(rel: str) -> str:
    """一篇的读书笔记（读后感在最上面）：/notes?path=…，只列这一篇。"""
    return f"{request.script_root}/notes?" + urllib.parse.urlencode({"path": rel})


@app.route("/notes")
def reading_notes():
    root = core_vault.vault_root()
    only = request.args.get("path") or ""   # 笔记页「读后感」里点进来的：只看这一篇
    parts = []
    for rel, mtime, n in core_notes.annotated_docs(root):
        if only and rel != only:
            continue
        try:
            text = _read_utf8(os.path.join(root, *rel.split("/")))
        except (OSError, AnnotateError):
            continue
        title, source, url = _note_origin(rel, text)
        bits = [f'<h2><a href="{html.escape(_note_page_url(rel))}">{html.escape(title)}</a></h2>']
        noted = sum(len(i["notes"]) for i in n["items"]) + len(n["loose"])
        meta = [source, f"{len(n['items'])} 处划线"] + ([f"{noted} 条批注"] if noted else [])
        meta.append(time.strftime("%Y-%m-%d 改过", time.localtime(mtime)))
        bits.append(f'<p class="rn-meta">{html.escape("  ".join(x for x in meta if x))}</p>')
        if n["reflection"]:
            bits.append(f'<div class="rn-refl"><p class="rn-label">读后感</p>{_md(n["reflection"])}</div>')
        last = None
        for it in n["items"]:
            if it["section"] != last and it["section"]:
                bits.append(f'<h3>{html.escape(_plain_inline(it["section"]))}</h3>')
            last = it["section"]
            bits.append(f'<blockquote>{_md(_plain_inline(it["mark"]))}</blockquote>')
            bits += [f'<p class="rn-note">{html.escape(t)}</p>' for t in it["notes"]]
        if n["loose"]:
            bits.append('<h3>其他批注</h3>' + "".join(f'<p class="rn-note">{html.escape(t)}</p>' for t in n["loose"]))
        md = core_notes.note_markdown(title, source, url, n)
        bits.append(f'<div class="rn-row"><button type="button" class="rn-copy" data-md="{html.escape(md)}">'
                    '复制成 Markdown</button></div>')
        parts.append(f'<section class="rnote">{"".join(bits)}</section>')
    intro = ('<h1>读书笔记</h1><p class="rn-intro">剪藏、播客和会议的稿子、信息里的文章、报告里划的线、写的批注和读后感，'
             '按最近改过的排。读的时候选中文字点「高亮」「批注」，读完在文末写读后感，这里就会多一篇。</p>')
    if only:
        intro = ""
        crumbs = [("书架", _url("")), ("笔记", f"{request.script_root}/jottings"), ("读书笔记", "")]
    else:
        crumbs = [("书架", _url("")), ("读书笔记", "")]
    body = intro + ("".join(parts) if parts else '<p class="rn-empty">还没有读书笔记。</p>')
    return _page("读书笔记", crumbs, f'<div class="rnotes">{body}</div>')


# ---- 笔记：随手记（Spark/笔记/，core/jottings.py）和读后感（写了「## 读后感」的文档，随手记除外）。
# 最上面一张卡只写数字和最近的几条，不调模型（同手机书架「笔记」）。只有划线、批注的在「读书笔记」页（/notes），不在这里

_JOT_SORTS = (("updated", "最近修改"), ("created", "创建时间"), ("name", "名称"))


def _ago(dt: datetime, now: datetime) -> str:
    """今天 21:42 / 昨天 / 3 天前 / 2026-11-02（按本机时区算哪天）。"""
    a, b = doctime.local(dt), doctime.local(now)
    days = (b.date() - a.date()).days
    if days <= 0:
        return "今天 " + a.strftime("%H:%M")
    if days == 1:
        return "昨天"
    if days < 7:
        return f"{days} 天前"
    return a.strftime("%Y-%m-%d")


@app.route("/jottings")
def jottings_page():
    root = core_vault.vault_root()
    now = doctime.now()
    by = request.args.get("sort") or "updated"
    if by not in dict(_JOT_SORTS):
        by = "updated"
    sr = request.script_root
    new_url = f"{sr}/jottings/new"
    s = core_jottings.summary(root, now)
    items = core_jottings.sort(core_jottings.list_all(root), by)
    esc = html.escape
    parts = ['<h1>笔记</h1><p class="lede">随手记和读后感。随手记是自己写下的，一条一篇；'
             '读后感是读完一篇在文末写下的。只划了线、写了批注的在<a href="' + esc(sr) + '/notes">读书笔记</a>里。</p>']
    if s["jottings"] or s["reflections"]:
        recent = "".join(
            f'<li><a href="{esc(_note_page_url(r["rel"]) if r["kind"] == core_jottings.KIND_JOTTING else _reflection_url(r["rel"]))}"><span class="name">{esc(r["title"])}</span>'
            f'<span class="kind">{esc(r["kind"])}</span><span class="when">{esc(_ago(r["at"], now))}</span></a></li>'
            for r in s["recent"])
        parts.append(
            f'<section class="jt-card" aria-label="最近更新"><p class="jt-head">最近更新 · {esc(_ago(s["latest"], now))}</p>'
            f'<p class="jt-counts">随手记 {s["jottings"]} 篇 · 读后感 {s["reflections"]} 篇</p>'
            f'<p class="jt-week">近 7 天：新增 {s["added"]}，修改 {s["edited"]}</p>'
            f'<ul class="jt-recent">{recent}</ul></section>')
    else:
        parts.append('<p class="empty">还没有笔记。想到什么随手记一条；读完一篇在文末写下读后感，也会收在这里。</p>'
                     f'<p><a class="btn" href="{esc(new_url)}">写一条</a></p>')
    if items:
        current = ' aria-current="page"'
        nav = "".join(f'<a href="?{urllib.parse.urlencode({"sort": v})}"{current if v == by else ""}>{t}</a>'
                      for v, t in _JOT_SORTS)
        rows = []
        for j in items:
            rel = j["rel"].split("/", 1)[1]
            when = j["created"] if by == "created" else j["updated"]
            star = '<span class="kind" aria-label="星标">★</span>' if j["starred"] else ""
            edit = f"{sr}/jottings/edit?" + urllib.parse.urlencode({"path": rel})
            tail = f'{esc(j["excerpt"])}　' if j["excerpt"] else ""
            rows.append(f'<li class="clip"><a href="{esc(_url(rel))}"><span class="date">{esc(_ago(when, now))}</span>'
                        f'<span class="name">{esc(j["title"])}</span>{star}</a>'
                        f'<p class="clip-tldr">{tail}<a class="jt-editlink" href="{esc(edit)}">编辑</a></p></li>')
        parts.append(f'<h2>随手记<span class="count">{len(items)} 篇</span></h2>'
                     f'<nav class="tagbar" aria-label="排序">{nav}</nav><ul class="list clips">{"".join(rows)}</ul>')
    refl = core_jottings.reflection_docs(root)
    if refl:
        rows = []
        for rel, mtime, n in refl:
            try:
                text = _read_utf8(os.path.join(root, *rel.split("/")))
            except (OSError, AnnotateError):
                continue
            title, source, _url_ = _note_origin(rel, text)
            first = next((ln.strip() for ln in n["reflection"].split("\n") if ln.strip()), "")   # 同手机 ReadingNote.teaser
            rows.append(f'<li class="clip"><a href="{esc(_reflection_url(rel))}"><span class="date">'
                        f'{esc(_ago(datetime.fromtimestamp(mtime).astimezone(), now))}</span>'
                        f'<span class="name">{esc(title)}</span></a>'
                        f'<p class="clip-tldr">{esc(first)}</p><p class="jt-source">{esc(source)}</p></li>')
        parts.append(f'<h2>读后感<span class="count">{len(rows)} 篇</span></h2><ul class="list clips">{"".join(rows)}</ul>')
    actions = f'<a class="btn" href="{esc(new_url)}">写一条</a>'
    return _page("笔记", [("书架", _url("")), ("笔记", "")], f'<div class="jottings">{"".join(parts)}</div>', actions=actions)


@app.route("/jottings/new")
@app.route("/jottings/edit")
def jotting_editor():
    """写一条、改一条：标题 + 正文。脚本（static/jottings.js）把打的字随时存在浏览器本地，⌘S 保存；
    保存时带上打开时那一版的指纹，文件在别处改过就不覆盖。"""
    sr = request.script_root
    rel, title, body, base = "", "", "", ""
    back = f"{sr}/jottings"
    if request.path.endswith("/edit"):
        path = _resolve(request.args.get("path") or "")
        if not path or not os.path.isfile(path) or not core_jottings.is_path(_vault_rel(path)):
            abort(404)
        try:
            text = _read_utf8(path)
        except (OSError, AnnotateError):
            abort(404)
        rel = _rel(path)
        title = core_jottings.parse(text, os.path.basename(path))["title"]
        body = core_jottings.editable_body(text)
        base = core_jottings.sha256(text)
        back = _url(rel)
    heading = "改随手记" if base else "写一条笔记"
    esc = html.escape
    hint = ('<p class="jt-hint">划线、批注、读后感在阅读页上加。框里的 ==…== 是划线，[^note-1] 是批注号；'
            '删掉批注号，那条批注跟着删。读后感和批注的内容不在框里，不会被改动。</p>') if base else ""
    form = (f'<form class="jt-edit" id="jt-edit" data-api="{esc(sr)}/api" data-path="{esc(rel)}" data-base="{esc(base)}">'
            f'<h1>{heading}</h1>'
            '<label class="jt-label" for="jt-title">标题</label>'
            f'<input id="jt-title" type="text" maxlength="{core_jottings.MAX_TITLE}" autocomplete="off" '
            f'placeholder="可以不填，用正文第一行" value="{esc(title)}">'
            '<label class="jt-label" for="jt-body">正文</label>'
            f'<textarea id="jt-body" rows="18" maxlength="{core_jottings.MAX_BODY}" placeholder="想到什么写什么，可以用 Markdown">'
            f'{esc(body)}</textarea>{hint}'
            '<div class="jt-row"><button type="submit" class="jt-save">保存</button>'
            f'<a class="jt-cancel" href="{esc(back)}">取消</a>'
            '<span class="jt-status" role="status" aria-live="polite"></span></div></form>')
    return _page(heading, [("书架", _url("")), ("笔记", f"{sr}/jottings"), (heading, "")], form, scripts=("jottings.js",))


@app.route("/api/jottings/save", methods=["POST"])
def api_jottings_save():
    """存随手记：带 path（相对 Spark/）是改那一条，要带 base（打开时那一版的 SHA-256）；不带 path 是新建一条。"""
    data = request.get_json(silent=True) or {}
    title, body = str(data.get("title") or ""), str(data.get("body") or "")
    rel = str(data.get("path") or "")
    try:
        if rel:
            path = _resolve(rel)
            if not path or not core_jottings.is_path(_vault_rel(path)):
                raise core_jottings.JottingError("这不是一条随手记")
            core_jottings.update(_vault_rel(path), title, body, str(data.get("base") or ""))
        else:
            path = os.path.join(core_vault.vault_root(), *core_jottings.create(title, body).split("/"))
        text = _read_utf8(path)
    except core_jottings.Conflict as e:
        return jsonify({"error": str(e)}), 409
    except (core_jottings.JottingError, AnnotateError) as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    return jsonify({"ok": True, "path": _rel(path), "url": _url(_rel(path)), "base": core_jottings.sha256(text)})


@app.route("/api/retitle", methods=["POST"])
def api_retitle():
    """Mac App 里改文章（剪藏、论文、信息文章）、复盘的名称。信息文章顺手跟上处理记录里存的标题（core/feed_ledger）。"""
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()
    try:
        path = _annotate_target(data)
        if not _retitle_ok(path):
            raise AnnotateError("只有文章和复盘能改名称")
        if not title or len(title) > 200 or "\n" in title:
            raise AnnotateError("名称不能是空的，也不能太长")
        with core_clips.DOC_LOCK:
            full, _, _ = _read_checked(path, str(data.get("mtime") or ""))
            atomic.write_text(path, _retitled(full, title))
            rel = _vault_rel(path)
            if core_clips.is_clip_path(rel):
                core_clips.rebuild_index("", core_clips.clip_folder(rel))
            elif core_clips.is_feed_article(rel):
                core_feed_ledger.patch_file(path, title=title)
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    _changed()   # 只改了名称（文件头和标题行），文件名不变：edit
    return jsonify({"ok": True, "mtime": _mtime(path), "title": title})


def _remark_json(fn):
    """备注接口的公共外壳：RemarkError 换成状态码和说明。"""
    try:
        return fn()
    except core_remarks.Conflict as e:
        return jsonify({"error": str(e), "cur": e.cur}), 409
    except core_remarks.RemarkError as e:
        return jsonify({"error": str(e)}), e.status
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500


def _remark_path(raw) -> str:
    """相对 Spark/ 的路径；不能读写的（点开头、保险箱、跑出 Spark/）当找不到。"""
    path = _resolve(str(raw or ""))
    if not path:
        raise core_remarks.NotFound("找不到这个文件")
    return _vault_rel(path)[len(core_vault.SPARK_DIRNAME) + 1:]


@app.route("/api/remark")
def api_remark_get():
    """读一篇的备注：?path=相对 Spark/ 的文章路径。{note, store: file|side, target, editable}。"""
    def run():
        rel = _remark_path(request.args.get("path"))
        if core_layout.is_vault_rel(rel):
            raise core_remarks.NotFound("找不到这个文件")
        return jsonify(core_remarks.get(rel))
    return _remark_json(run)


@app.route("/api/remark", methods=["POST"])
def api_remark_set():
    """写一篇的备注：{path, note, base_note}。base_note 是调用方看到的旧备注；现在的值跟它不一样回 409（带 cur）。"""
    data = request.get_json(silent=True) or {}

    def run():
        if not isinstance(data.get("note"), str) or not isinstance(data.get("base_note", ""), str):
            raise core_remarks.RemarkError("note、base_note 要写成字符串")
        rel = _remark_path(data.get("path"))
        got = core_remarks.set_any(rel, data["note"], data.get("base_note", ""))
        out = {"ok": True, "note": got["note"]}
        if got["status"] == "same":
            out["same"] = True
        return jsonify(out)
    return _remark_json(run)


@app.route("/api/remark/source")
def api_remark_source_get():
    def run():
        return jsonify(core_remarks.get_source(str(request.args.get("rel") or "")))
    return _remark_json(run)


@app.route("/api/remark/source", methods=["POST"])
def api_remark_source_set():
    data = request.get_json(silent=True) or {}

    def run():
        if not isinstance(data.get("note"), str) or not isinstance(data.get("base_note", ""), str):
            raise core_remarks.RemarkError("note、base_note 要写成字符串")
        got = core_remarks.write_source(str(data.get("rel") or ""), data["note"], data.get("base_note", ""),
                                        name=str(data.get("name") or ""))
        return jsonify({"ok": True, "note": got["note"]})
    return _remark_json(run)


@app.route("/api/event_dates", methods=["POST"])
def api_event_dates():
    """会议文件夹页上改会议时间：{folder, start, end}，start 空着是清掉手动填的（回到自动）。
    拿着跟流水线同一把处理记录的锁读改写（core/summit_dates.set_manual），跨站请求由 web_guard 挡掉。"""
    data = request.get_json(silent=True) or {}
    start, end = data.get("start") or "", data.get("end") or ""
    if not isinstance(start, str) or not isinstance(end, str):
        return jsonify({"error": "日期要写成 2026-10-13 这样"}), 400
    folder = _event_folder(str(data.get("folder") or ""))
    if folder is None:
        return jsonify({"error": "只有会议文件夹能改会议时间"}), 400
    try:
        r = summit_dates.set_manual(folder, start, end)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写处理记录失败：{e}"}), 500
    with _EVENT_CACHE_LOCK:
        _EVENT_CACHE.pop(folder, None)
    _changed()   # 改的是会议文件夹的处理记录（.manifest.json，跟着同步到手机）
    return jsonify({"ok": True, "eventDates": _event_json(r)})


@app.route("/api/delete", methods=["POST"])
def api_delete():
    """Mac App 里删一篇文章（剪藏、论文、信息文章）或复盘：移进废纸篓，跟手机删了交给电脑的做法一样（remote_tasks.delete_file）。
    信息文章另在处理记录里标上删掉了（core/feed_ledger.mark_deleted），以后不再列进新内容。"""
    data = request.get_json(silent=True) or {}
    try:
        path = _annotate_target(data)
        if not _retitle_ok(path):
            raise AnnotateError("只有文章和复盘能删")
        # source=mac：没有手机废纸篓，不会有「彻底删除」来释放图片，清理工具把它用过的图按拿不准算
        with remote_tasks.vault_kinds() as kinds:
            message = remote_tasks.delete_file({"path": _vault_rel(path), "source": "mac"})
    except (AnnotateError, remote_tasks.TaskError) as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"移进废纸篓失败：{e}"}), 500
    remote_tasks.notify_written("reader_delete", kinds)   # 移进了废纸篓发 remove；已经没有了不发
    return jsonify({"ok": True, "message": message})


def _clip_image_target(data: dict) -> tuple[str, str]:
    path = _annotate_target(data)
    if not core_clips.is_article_path(_vault_rel(path)):
        raise AnnotateError("只有文章里的图能重下、删除")
    src = str(data.get("src") or "")
    if not core_clips.local_src_ok(src):
        raise AnnotateError("这张图不是剪藏存下的")
    return path, src


@app.route("/api/clip_image", methods=["POST"])
def api_clip_image():
    """剪藏里的一张图：action=retry 打开原文找到地址重下，action=remove 从文章里删掉（同手机）。"""
    data = request.get_json(silent=True) or {}
    try:
        path, src = _clip_image_target(data)
        mtime = str(data.get("mtime") or "")
        if data.get("action") == "remove":
            with core_clips.DOC_LOCK:
                full, _, _ = _read_checked(path, mtime)
                new = core_clips.without_image(full, src)
                if new == full:
                    raise AnnotateError("文章里没有这张图")
                atomic.write_text(path, new)
        elif data.get("action") == "retry":
            full, _, _ = _read_checked(path, mtime)
            why = core_clips.redownload_image(full, src, "", core_clips.article_folder(_vault_rel(path)))
            if why:
                raise AnnotateError(why)
        else:
            raise AnnotateError("不认识的操作")
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    _changed()   # 删了图（改了文章）或重下了图（attachments/ 里多了文件）
    return jsonify({"ok": True, "mtime": _mtime(path), "html": _render_body(path, str(data.get("view") or ""))})


@app.route("/api/article/images", methods=["POST"])
def api_article_images():
    """打开文章时本地图片没有：按来源表补下（core/clips.ensure_images）。不改文章。
    返回 {downloaded, failed, missing_source}，都是正文里的写法 attachments/<名>。"""
    data = request.get_json(silent=True) or {}
    try:
        rel = _vault_rel(_annotate_target(data))
        if not core_clips.is_article_path(rel):
            raise AnnotateError("只有文章里的图能补下")
        result = core_clips.ensure_images(core_vault.vault_root(), rel)
    except (AnnotateError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"补图失败：{e}"}), 500
    if result.get("downloaded"):
        _changed()   # 文章没改，attachments/ 里补下了图：同步过去
    return jsonify({"ok": True, **result})


@app.route("/api/followup", methods=["POST"])
def api_followup():
    """复盘继续追问（同手机）：答案接在复盘末尾，返回重新排好的正文。"""
    from core import review as core_review
    data = request.get_json(silent=True) or {}
    try:
        path = _annotate_target(data)
        rel = _vault_rel(path)
        if not core_review.is_review_path(rel):
            raise AnnotateError("只有复盘能继续追问")
        _read_checked(path, str(data.get("mtime") or ""))
        core_review.followup(rel, str(data.get("question") or ""))
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except core_review.ReviewError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    return jsonify({"ok": True, "mtime": _mtime(path), "html": _render_body(path, str(data.get("view") or ""))})


@app.route("/api/paper_pdf")
def api_paper_pdf():
    """论文的 PDF 原件（PDF 页签的 iframe）：只给 Spark/论文/attachments/<16 位 hex>.pdf，路径 realpath 后不能出这个文件夹。"""
    real = core_paper_read.pdf_file(core_vault.vault_root(), request.args.get("key") or "")
    if not real:
        abort(404)
    return send_file(real, mimetype="application/pdf", conditional=True)


@app.route("/api/paper_ask/save", methods=["POST"])
def api_paper_ask_save():
    """论文的「存进本文」：几组追问写进这篇末尾的「## 追问」一节（core/paper_read.save 在锁里重新读盘再接上），
    返回重排好的正文。不比 mtime：只往后加，不会盖掉页面打开以后别处写进去的东西。"""
    from core import review as core_review
    data = request.get_json(silent=True) or {}
    try:
        path = _annotate_target(data)
        rel = _vault_rel(path)
        if not core_clips.is_paper_path(rel):
            raise AnnotateError("只有论文能存追问")
        core_paper_read.save(rel, data.get("turns"))
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 400
    except core_review.ReviewError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    return jsonify({"ok": True, "mtime": _mtime(path), "html": _render_body(path, str(data.get("view") or ""))})


@app.route("/api/read_ping", methods=["POST"])
def api_read_ping():
    """页面打开停留够久才算读过（static/reader.js 发来）：只点开看一眼不进阅读记录，复盘才准。"""
    try:
        path = _annotate_target({"path": str((request.get_json(silent=True) or {}).get("path") or "")})
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 400
    _log_read(path)
    return jsonify({"ok": True})


@app.route("/api/highlight", methods=["POST"])
def api_highlight():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    try:
        path = _annotate_target(data)
        if not text.strip() or len(text) > MAX_SELECTION_CHARS:
            raise AnnotateError("选中的文字是空的，或者太长了")
        if data.get("in_summary"):
            raise AnnotateError("这里是高亮汇总；要取消某条，到原文里点那处高亮")
        with core_clips.DOC_LOCK:   # 重读到写回之间不让别的写（手机交来的存、存进本文、补摘要翻译）插进来
            before = _read_utf8(path)
            if data.get("remove"):
                try:
                    nth = int(data.get("nth") or 0)
                except (TypeError, ValueError):
                    raise AnnotateError("nth 要是数字") from None
                _unhighlight(path, str(data.get("mtime") or ""), text, nth)
            else:
                _highlight(path, str(data.get("mtime") or ""), text, str(data.get("before") or ""))
            _remember_edit(path, before)
            changed = _read_utf8(path) != before   # 已经整个划过了：_highlight 不写文件
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    if changed:
        _changed()
    return jsonify({"ok": True, "mtime": _mtime(path), "html": _render_body(path, str(data.get("view") or ""))})


@app.route("/api/deck_highlights")
def api_deck_highlights():
    try:
        _deck, report = _deck_report(request.args.get("deck") or "")
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"items": _deck_highlights(report)})


@app.route("/api/deck_highlight", methods=["POST"])
def api_deck_highlight():
    data = request.get_json(silent=True) or {}
    text = " ".join(str(data.get("text") or "").split())
    try:
        slide = int(data.get("slide") or 0)
    except (TypeError, ValueError):
        slide = 0
    try:
        deck, report = _deck_report(str(data.get("deck") or ""))
        if not text or len(text) > MAX_SELECTION_CHARS or slide < 1:
            raise AnnotateError("选中的文字是空的，或者太长了")
        with core_clips.DOC_LOCK:
            old = _read_utf8(report)
            if data.get("remove"):
                want = _norm(text)
                _remove_summary_line(report, lambda ln: bool((m := _DECK_LINE_RE.match(ln)))
                                     and int(m.group(2)) == slide and _norm(m.group(1)) == want)
            else:
                link = f"{os.path.basename(deck)}#{slide}"
                _add_summary_line(report, f"- {text}（[演示第 {slide} 页](<{link}>)）")
            changed = _read_utf8(report) != old   # 已经有这一条、要删的没有：文件不动
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    if changed:
        _changed()
    return jsonify({"ok": True, "items": _deck_highlights(report)})


@app.route("/api/excerpt", methods=["POST"])
def api_excerpt():
    """摘录：先试着在原文里高亮这段（引用时用带格式的原文），对不上也照样存摘录。"""
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    thought = str(data.get("thought") or "")[:2000]
    try:
        path = _annotate_target(data)
        if _rel(path) == EXCERPTS_NAME:
            raise AnnotateError("这里就是摘录本身")
        if not text.strip() or len(text) > MAX_SELECTION_CHARS:
            raise AnnotateError("选中的文字是空的，或者太长了")
        quote, note = text, ""
        with core_clips.DOC_LOCK:
            before = _read_utf8(path)
            excerpts_new = not os.path.isfile(os.path.join(_root(), EXCERPTS_NAME))
            try:
                quote = _highlight(path, str(data.get("mtime") or ""), text, str(data.get("before") or ""))
            except AnnotateError as e:
                if "改过了" in str(e):
                    raise
                if "已经高亮过了" not in str(e):
                    note = f"摘录存好了，但没加高亮：{e}"
            saved = _add_excerpt(path, quote, thought)
            marked = _read_utf8(path) != before
    except AnnotateError as e:
        return jsonify({"error": str(e)}), 409 if "改过了" in str(e) else 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    # 摘录本第一次写是一篇新笔记（new），之后是往里加（edit）；原文加了高亮也是 edit。每种只发一次
    for kind in sorted({"new" if excerpts_new else "edit"} | ({"edit"} if marked else set())):
        _changed(kind, "reader_excerpt")
    return jsonify({"ok": True, "mtime": _mtime(path), "html": _render_body(path, str(data.get("view") or "")),
                    "note": note, "excerpts_url": _url(saved)})


# ---------------------------------------------------------------- 导入的主题

@app.route("/themes/<name>")
def theme_css(name):
    m = re.fullmatch(r"(t[0-9a-f]{10})\.css", name)
    path = reader_themes.css_path(m.group(1)) if m else None
    if not path:
        abort(404)   # 删掉了或者 id 不对：页面上 theme.js 收到加载失败，退回内置配色
    resp = send_file(path, mimetype="text/css", max_age=0, conditional=True)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def _theme_list() -> list[dict]:
    return [{**t, "summary": reader_themes.summary_text(t)} for t in reader_themes.list_themes()]


@app.route("/api/themes", methods=["GET", "POST"])
def api_themes():
    """GET：导入过的主题。POST {"css": "...", "name": "...", "filename": "..."}：清洗后存下。
    跨站 POST 由 web_guard 挡掉。"""
    if request.method == "GET":
        return jsonify({"themes": _theme_list(), "max_bytes": reader_themes.MAX_CSS_BYTES})
    # JSON 里转义会让体积变大一些，这里只挡明显超大的请求，CSS 本身的上限在 sanitize 里查
    if (request.content_length or 0) > reader_themes.MAX_CSS_BYTES * 3:
        return jsonify({"error": "文件太大，最多 1 MB"}), 413
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("css"), str):
        return jsonify({"error": "请求格式不对，应该是 {\"css\": \"…\"}"}), 400
    try:
        entry = reader_themes.import_theme(data["css"], name=str(data.get("name") or ""),
                                           filename=str(data.get("filename") or ""))
    except reader_themes.ThemeError as e:
        rep = e.report
        return jsonify({"error": str(e), "report": rep}), 400
    except OSError as e:
        return jsonify({"error": f"保存主题失败：{e}"}), 500
    return jsonify({"ok": True, "theme": {**entry, "summary": reader_themes.summary_text(entry)},
                    "themes": _theme_list()})


@app.route("/api/themes/<theme_id>", methods=["DELETE"])
@app.route("/api/themes/<theme_id>/delete", methods=["POST"])
def api_theme_delete(theme_id: str):
    if not reader_themes.valid_id(theme_id):
        return jsonify({"error": "主题 id 不对"}), 400
    try:
        if not reader_themes.delete_theme(theme_id):
            return jsonify({"error": "没有这个主题"}), 404
    except OSError as e:
        return jsonify({"error": f"删除失败：{e}"}), 500
    return jsonify({"ok": True, "themes": _theme_list()})


@app.route("/api/clips", methods=["POST"])
def api_add_clip():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="剪藏内容格式不对"), 400
    try:
        return jsonify(clip_capture.start(data)), 202
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/papers", methods=["POST"])
def api_add_paper():
    """添加论文（阅读页、Mac App）：{url, later?}，任何链接都存为论文。跟剪藏共用一个任务位，进度用 /api/clips/<id> 查。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="论文的链接不对"), 400
    try:
        return jsonify(core_papers.start(data)), 202
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/papers/upload", methods=["POST"])
def api_upload_paper():
    """上传一份 PDF 存为论文（multipart，字段 file，可选 later=true）。超过 50MB、不是 PDF（看内容开头）的拒绝。"""
    from core import sources
    from werkzeug.exceptions import RequestEntityTooLarge
    # 只管这个接口：分块传输（没有 Content-Length）的请求体读到上限就停，不整个写进临时文件
    request.max_content_length = sources.PDF_MAX_BYTES + core_papers.UPLOAD_SLACK
    if (request.content_length or 0) > request.max_content_length:
        return jsonify(error=sources.PDF_TOO_BIG_MESSAGE), 413
    try:
        f = request.files.get("file")
    except RequestEntityTooLarge:
        return jsonify(error=sources.PDF_TOO_BIG_MESSAGE), 413
    if f is None:
        return jsonify(error="没有收到 PDF 文件"), 400
    data = f.read(sources.PDF_MAX_BYTES + 1)
    try:
        return jsonify(core_papers.start_upload(data, f.filename or "", later=request.form.get("later") == "true")), 202
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 413 if len(data) > sources.PDF_MAX_BYTES else 400


@app.route("/api/clips/fill", methods=["POST"])
def api_fill_clips():
    """已存的文章（剪藏、论文、信息文章）补摘要、补翻译（Mac App）：缺什么补什么，或者摘要重写。"""
    data = request.get_json(silent=True)
    if isinstance(data, dict) and isinstance(data.get("paths"), list):
        # Mac 那边给的是阅读页的路径（剪藏/…、信息跟进/…），换成笔记库里的
        data = dict(data, paths=[p if not isinstance(p, str) or core_clips.is_article_path(p)
                                 else f"{core_vault.SPARK_DIRNAME}/{p}" for p in data["paths"]])
    try:
        return jsonify(clip_capture.start_fill(data)), 202
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/clips/video", methods=["POST"])
def api_download_clip_video():
    """下载文章里存了链接的视频：{path: 阅读页的路径或笔记库里的, confirm?: true}。超过 100MB 先回 {needs_confirm, size, seconds}
    （HTTP 200，不开任务），带 confirm 再来才下。进度用 /api/clips/<id> 查（core/clip_video）。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="要下载的文章不对"), 400
    p = data.get("path")
    if isinstance(p, str) and not core_clips.is_article_path(p):
        data = dict(data, path=f"{core_vault.SPARK_DIRNAME}/{p}")
    try:
        r = clip_video.start(data)
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400
    return jsonify(r), 200 if r.get("needs_confirm") else 202


@app.route("/api/clips/video/confirm")
def api_clip_video_confirm():
    """超过 100MB、等用户确认的待下载视频：{items: [{path, size, seconds}]}（core/clip_video.confirm_list）。"""
    return jsonify(items=clip_video.confirm_list())


@app.route("/api/clips/video/ignore", methods=["POST"])
def api_clip_video_ignore():
    """待确认列表的「忽略」：{path}。去掉待下载标记，不再问。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="要处理的文章不对"), 400
    p = data.get("path")
    if isinstance(p, str) and not core_clips.is_article_path(p):
        p = f"{core_vault.SPARK_DIRNAME}/{p}"
    try:
        return jsonify(ok=True, changed=clip_video.ignore(p))
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/clips/refetch", methods=["POST"])
def api_refetch_clip():
    """占位剪藏补抓正文：{path: 阅读页的路径（剪藏/…）或笔记库里的（Spark/剪藏/…）, article?: Mac App 抓好的}。
    带 force: true 时已有正文的文章（剪藏、论文、剪藏写法的信息文章）也重新抓（clip_capture.start_refetch）。
    跟添加剪藏共用一个任务位，进度用 /api/clips/<id> 查。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="要补抓的剪藏不对"), 400
    p = data.get("path")
    if isinstance(p, str) and not core_clips.is_article_path(p):
        data = dict(data, path=f"{core_vault.SPARK_DIRNAME}/{p}")
    try:
        return jsonify(clip_capture.start_refetch(data)), 202
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/track/translate", methods=["POST"])
def api_translate_track():
    """已有的信息文章补译文：{paths: [阅读页的路径（信息跟进/<订阅>/x.md）]}，没译的整篇译，译了一部分的只补没译的段落。
    跟剪藏的补翻译共用一个任务位，进度用 /api/track/translate/<id>（或 /api/clips/<id>）查。"""
    data = request.get_json(silent=True)
    if isinstance(data, dict) and isinstance(data.get("paths"), list):
        data = dict(data, paths=[p if not isinstance(p, str) or p.startswith(core_vault.SPARK_DIRNAME + "/")
                                 else f"{core_vault.SPARK_DIRNAME}/{p}" for p in data["paths"]])
    try:
        # 本机 Ollama 有别的任务在跑时不开始（busy_jobs 由 spark.py 接上，跟起草读后感同一套）
        return jsonify(core_track.start_fill(data, busy=busy_jobs)), 202
    except remote_tasks.TaskError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/track/translate/<job_id>")
def api_translate_track_status(job_id):
    result = clip_capture.status(job_id)
    return (jsonify(result), 200) if result and result.get("kind") == "track" else (jsonify(error="找不到翻译任务"), 404)


@app.route("/api/clips/<job_id>")
def api_clip_status(job_id):
    result = clip_capture.status(job_id)
    return (jsonify(result), 200) if result else (jsonify(error="找不到剪藏任务"), 404)


# ---------------------------------------------------------------- 标签索引（core/tags.py）

@app.route("/api/tags")
def api_tags():
    """标签云：{tags: [{tag, count, kind}]（count ≥ min，默认 3）, total: 全部条目数}。"""
    try:
        least = max(1, int(request.args.get("min") or 3))
    except ValueError:
        return jsonify(error="min 要是整数"), 400
    root = core_vault.vault_root()
    index = core_tags.load(root)
    items = core_tags.all_items(root, index)
    return jsonify(tags=core_tags.cloud(least, root, items=items, index=index), total=len(items))


@app.route("/api/tags/items")
def api_tag_items():
    """一个标签（先过别名）下的条目，按日期新到旧：{tag: 正式标签, items: [...]}。"""
    tag = (request.args.get("tag") or "").strip()
    if not tag:
        return jsonify(error="要给 tag"), 400
    root = core_vault.vault_root()
    index = core_tags.load(root)
    return jsonify(tag=core_tags.resolve(tag, index["aliases"]), items=core_tags.items_for(tag, root, index=index))


def _tag_tables(data: dict):
    return jsonify(aliases=data["aliases"], kinds=data["kinds"], sources=data.get("sources") or {})


@app.route("/api/tags/aliases")
def api_tag_aliases():
    return _tag_tables(core_tags.load(core_vault.vault_root()))


@app.route("/api/tags/alias", methods=["POST"])
def api_tag_alias():
    """{src, dst}：src 这种写法以后算 dst；dst 为空表示去掉 src 的别名。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("src"), str) or not isinstance(data.get("dst") or "", str):
        return jsonify(error="要给 src 和 dst"), 400
    try:
        if (data.get("dst") or "").strip():
            return _tag_tables(core_tags.set_alias(data["src"], data["dst"]))
        return _tag_tables(core_tags.remove_alias(data["src"]))
    except core_tags.TagsError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/tags/kind", methods=["POST"])
def api_tag_kind():
    """{tag, kind}：kind 是 tech / org / biz。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("tag"), str) or not isinstance(data.get("kind"), str):
        return jsonify(error="要给 tag 和 kind"), 400
    try:
        return _tag_tables(core_tags.set_kind(data["tag"], data["kind"]))
    except core_tags.TagsError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/tags/source", methods=["POST"])
def api_tag_source():
    """{folder, tag}：来自这个文件夹（相对 Spark/，如「信息跟进/a16z」）的播客、演讲、信息文章都算在 tag 下；tag 为空表示去掉这条。"""
    data = request.get_json(silent=True)
    tag = data.get("tag", "") if isinstance(data, dict) else None
    if tag is None:
        tag = ""
    if not isinstance(data, dict) or not isinstance(data.get("folder"), str) or not isinstance(tag, str):
        return jsonify(error="要给 folder 和 tag"), 400
    try:
        return _tag_tables(core_tags.set_source(data["folder"], tag))
    except core_tags.TagsError as e:
        return jsonify(error=str(e)), 400


@app.route("/api/tags/fill", methods=["POST"])
def api_tag_fill():
    """开补标签任务：{limit?, dry_run?, kinds?, model?}。model：这一次用哪个模型，不填用设置里的。dry_run 不写 .tags.json，结果写到 ~/.spark/tags-preview.json；
    kinds 为真时改成给没有类别的标签补类别。返回 {id}，进度用 /api/tags/fill/<id> 查。"""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="参数格式不对"), 400
    limit = data.get("limit")
    if limit is not None and (type(limit) is not int or limit < 1):
        return jsonify(error="limit 要是正整数"), 400
    model = data.get("model") or ""
    if not isinstance(model, str) or not re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._:/-]{0,99})?", model):
        return jsonify(error="model 写法不对"), 400
    from core import settings as core_settings
    preview = os.path.join(os.path.dirname(core_settings.settings_path()), "tags-preview.json")
    try:
        if data.get("dry_run") is True:
            os.makedirs(os.path.dirname(preview), exist_ok=True)
        job_id = core_tags.start_fill(limit=limit, dry_run=data.get("dry_run") is True,
                                      kinds=data.get("kinds") is True, preview_path=preview, model=model)
    except core_tags.TagsError as e:
        return jsonify(error=str(e)), 400
    return jsonify(id=job_id), 202


@app.route("/api/tags/fill/<job_id>")
def api_tag_fill_status(job_id):
    result = core_tags.status(job_id)
    return (jsonify(result), 200) if result else (jsonify(error="找不到补标签任务"), 404)


# ---------------------------------------------------------------- 整理规则（core/organize_rules.py：折叠）

@app.route("/api/organize/rules")
def api_organize_rules():
    """存下的折叠规则：{rules: [{id, kind, name, where, conditions, created_at}]}。"""
    from core import organize_rules, tag_organize
    rules = organize_rules.load()
    return jsonify({"rules": [dict(r, conditions=tag_organize.describe_where(r["where"])) for r in rules]})


@app.route("/api/organize/rules/<rule_id>", methods=["DELETE"])
def api_organize_rule_delete(rule_id):
    """直接删掉一条（规则列表上的「删除」）。在对话里说「删掉那条」走 delete_rule 指令，可以撤销。"""
    from core import organize_rules
    if not organize_rules.RULE_ID_RE.fullmatch(rule_id or ""):
        return jsonify({"error": "规则 id 写法不对"}), 400
    try:
        gone = organize_rules.remove(rule_id)
    except organize_rules.RulesError as e:
        return jsonify({"error": str(e)}), 400
    if gone is None:
        return jsonify({"error": "没有这条规则（可能已经删掉了）"}), 404
    return jsonify({"ok": True, "removed": gone})


# ---------------------------------------------------------------- 和智能体一起整理标签（core/tag_organize.py）

def _organize(fn, *args):
    """调 core/tag_organize 的一步：OrganizeError、StoreError 当 400 带原因返回。"""
    from core import tag_chats, tag_organize
    try:
        return jsonify(fn(*args))
    except (tag_organize.OrganizeError, tag_chats.StoreError, core_tags.TagsError) as e:
        return jsonify(error=str(e)), 400
    except OSError as e:   # 读写文件出错：带原因返回，页面上显示
        return jsonify(error=f"读写文件出错：{e.strerror or e}"), 500


def _organize_body(*keys):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or any(not isinstance(data.get(k), str) for k in keys):
        return None
    return data


@app.route("/api/tags/organize/chats")
def api_tag_organize_chats():
    """对话列表（最近的在前）。离上次清理满 7 天时先去掉最后一条消息早于 7 天前的对话。"""
    from core import tag_chats
    return _organize(lambda: {"chats": tag_chats.list_chats()})


@app.route("/api/tags/organize/chats/<chat_id>")
def api_tag_organize_chat_view(chat_id):
    """一段对话；指令卡片由服务端按存下的指令现在重新筛。"""
    from core import tag_chats, tag_organize
    return _organize(lambda: (tag_chats.check_chat_id(chat_id), tag_organize.view_chat(chat_id))[1])


@app.route("/api/tags/organize/chat", methods=["POST"])
def api_tag_organize_chat():
    """{text, chat_id?, turn?}：说一句（没有 chat_id 就新开一段），返回整段对话。turn 见 /api/tags/organize/stop。"""
    from core import tag_organize
    data = _organize_body("text")
    if data is None or not isinstance(data.get("chat_id") or "", str) or not isinstance(data.get("turn") or "", str):
        return jsonify(error="要给 text"), 400
    return _organize(lambda: tag_organize.chat(data["text"], data.get("chat_id") or None, turn=data.get("turn") or None))


@app.route("/api/tags/organize/stop", methods=["POST"])
def api_tag_organize_stop():
    """{turn}：用户点了「停下」。模型后来才回的那一轮不记进对话（core/tag_organize.stop_turn）。"""
    from core import tag_organize
    data = _organize_body("turn")
    if data is None or not tag_organize.stop_turn(data["turn"]):
        return jsonify(error="要给 turn"), 400
    return jsonify(stopped=True)


@app.route("/api/tags/organize/apply", methods=["POST"])
def api_tag_organize_apply():
    """{chat_id, plan_id, paths, shas?}：执行一条指令。服务端按存下的指令重新筛，只认 paths 里仍然命中的。
    shas（可选）：预览里每篇的 sha256；新的文件类操作执行时对不上的篇跳过。"""
    from core import tag_organize
    data = _organize_body("chat_id", "plan_id")
    if data is None or not isinstance(data.get("paths", []), list):
        return jsonify(error="要给 chat_id、plan_id、paths"), 400
    shas = data.get("shas")
    if shas is not None and not (isinstance(shas, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in shas.items())):
        return jsonify(error="shas 要是 {路径: sha256}"), 400
    return _organize(tag_organize.apply_plan, data["chat_id"], data["plan_id"], data.get("paths", []), "", None, shas)


@app.route("/api/tags/organize/undo", methods=["POST"])
def api_tag_organize_undo():
    """{chat_id, plan_id}：撤销这条指令执行过的那次。"""
    from core import tag_organize
    data = _organize_body("chat_id", "plan_id")
    if data is None:
        return jsonify(error="要给 chat_id、plan_id"), 400
    return _organize(tag_organize.undo_plan, data["chat_id"], data["plan_id"])


@app.route("/api/tags/organize/dismiss", methods=["POST"])
def api_tag_organize_dismiss():
    from core import tag_organize
    data = _organize_body("chat_id", "plan_id")
    if data is None:
        return jsonify(error="要给 chat_id、plan_id"), 400
    return _organize(tag_organize.dismiss_plan, data["chat_id"], data["plan_id"])


@app.route("/api/tags/organize/use_tag", methods=["POST"])
def api_tag_organize_use_tag():
    """{chat_id, plan_id, tag}：「改用 X」。"""
    from core import tag_organize
    data = _organize_body("chat_id", "plan_id", "tag")
    if data is None:
        return jsonify(error="要给 chat_id、plan_id、tag"), 400
    return _organize(tag_organize.use_tag, data["chat_id"], data["plan_id"], data["tag"])


@app.route("/api/tags/organize/clear", methods=["POST"])
def api_tag_organize_clear():
    """{chat_id} 清除一段，{all: true} 清除全部。改写对话文件，不删文件。"""
    from core import tag_chats
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="要给 chat_id 或 all"), 400
    if data.get("all") is True:
        return _organize(lambda: {"cleared": tag_chats.clear_all()})
    if not isinstance(data.get("chat_id"), str):
        return jsonify(error="要给 chat_id 或 all"), 400
    return _organize(lambda: {"cleared": int(tag_chats.clear_chat(data["chat_id"]))})


# ---------------------------------------------------------------- 折叠组的综述、智能体的名字（core/fold_digest.py、core/agent_profile.py）
# 方案：docs/方案-Spark智能体与折叠综述.md 第 3 节。页面的脚本在 static/fold.js、static/spark.js（CSP 不许内联脚本）。

def _fold_rule(rule_id: str):
    """(规则, 错误响应)：id 写法不对 400，没有这条 404。"""
    from core import fold_digest
    try:
        fold_digest.check_rule_id(rule_id)
    except fold_digest.DigestError as e:
        return None, (jsonify(error=str(e)), 400)
    rule = fold_digest.find_rule(rule_id)
    if rule is None:
        return None, (jsonify(error="没有这条折叠规则（可能已经删掉了）"), 404)
    return rule, None


def _fold_back() -> str:
    """阅读页带 ?fold=<规则 id>（从综述页点进来）：正文上面那一行「← 回到〈组名〉」；没带、规则不在了是空的。"""
    from core import fold_digest
    rid = request.args.get("fold") or ""
    try:
        rule = fold_digest.find_rule(fold_digest.check_rule_id(rid)) if rid else None
    except fold_digest.DigestError:
        rule = None
    if rule is None:
        return ""
    href = f"{request.script_root}/fold/{rid}"
    return f'<p class="fold-back"><a href="{html.escape(href)}">← 回到〈{html.escape(rule["name"])}〉</a></p>'


def _fold_payload(rule: dict) -> dict:
    """GET /api/fold/<id> 的内容：{rule, agent, members, digest 或 null, stale}。
    members 每篇带 read（读过没有，按阅读记录现算）和 url（阅读页地址，带 ?fold= 回得来）。"""
    from core import agent_profile, fold_digest, tag_organize
    members = fold_digest.members(rule["id"])
    read = {unicodedata.normalize("NFC", p) for p in _read_paths()}
    spark = core_vault.SPARK_DIRNAME
    rows = [dict({k: v for k, v in m.items() if k != "files"},
                 read=any(f"{spark}/{f}" in read for f in m["files"]),   # 一期节目任一文件读过就算（同列表的 read）
                 url=_url(m["id"]) + "?fold=" + rule["id"]) for m in members]
    digest = fold_digest.load(rule["id"])
    return {"rule": {"id": rule["id"], "name": rule["name"], "conditions": tag_organize.describe_where(rule["where"])},
            "agent": agent_profile.load_name(), "members": rows, "digest": digest,
            "prefix": fold_digest.shared_prefix([m["title"] for m in members]),   # 显示时行标题去掉的共同前缀
            "stale": fold_digest.is_stale(digest, [m["id"] for m in members])}


@app.route("/api/fold/<rule_id>")
def api_fold(rule_id):
    rule, err = _fold_rule(rule_id)
    return err or jsonify(_fold_payload(rule))


@app.route("/api/fold/<rule_id>/digest", methods=["POST"])
def api_fold_digest(rule_id):
    """现在写（或重写）这一组的综述，返回同 GET /api/fold/<id>。走设置里的模型（Ollama 按闸门一次一件）。
    同一组正在写回 409；没配模型、模型没回上来、回的不对回 400（带原因，页面上显示，可以再试一次）。"""
    from core import fold_digest
    rule, err = _fold_rule(rule_id)
    if err:
        return err
    try:
        fold_digest.generate(rule_id)
    except fold_digest.DigestBusy as e:
        return jsonify(error=str(e)), 409
    except fold_digest.DigestError as e:
        return jsonify(error=str(e)), 400
    except OSError as e:
        return jsonify(error=f"读写文件出错：{e.strerror or e}"), 500
    return jsonify(_fold_payload(rule))


@app.route("/fold/<rule_id>")
def fold_page(rule_id):
    """折叠组的综述页（Mac 的阅读栏打开它）。内容由 static/fold.js 取 /api/fold/<id> 后画；没有综述或过期就当场写。"""
    rule, err = _fold_rule(rule_id)
    if err:
        abort(err[1])
    sr = request.script_root
    name = html.escape(rule["name"])
    body = (f'<div class="fold" id="fold" data-api="{html.escape(sr)}/api/fold/{rule_id}">'
            f'<h1 class="fold-title">{name}</h1>'
            '<p class="fold-meta" id="fold-meta"></p>'
            '<section class="fold-digest" aria-label="综述">'
            '<div class="fold-summary" id="fold-summary"></div>'
            '<p class="fold-status" id="fold-status" role="status" aria-live="polite"></p>'
            '<p class="fold-sign" id="fold-sign" hidden><span id="fold-sign-text"></span> '
            '<button type="button" class="link-btn" id="fold-rewrite">现在重写</button></p>'
            '</section>'
            '<section class="fold-unread" id="fold-unread" hidden><h2>还没读的</h2><ul id="fold-unread-list"></ul></section>'
            '<div class="fold-switch" role="group" aria-label="排列方式">'
            '<button type="button" class="opt" data-by="theme" aria-pressed="true">按主题</button>'
            '<button type="button" class="opt" data-by="time" aria-pressed="false">按时间</button></div>'
            '<div class="fold-list" id="fold-list"></div>'
            '</div>')
    return _page(rule["name"], [("书架", _url("")), (rule["name"], "")], body, styles=("fold.css",), scripts=("fold.js",))


# ---------------------------------------------------------------- 订阅里定期发布的系列自动折叠（core/series_fold.py）
# Mac 列表顶上那一行（SeriesFoldBanner.swift）：自动建了规则的「撤销」、只建议的「折叠」、两种都能关掉。

@app.route("/api/series-fold")
def api_series_fold():
    """{notices: [{id, kind: created|suggested, folder, sub_name, name, count, rule_id, first, text, action}]}，新的在前。"""
    from core import series_fold
    try:
        return jsonify({"notices": series_fold.notices(_vault_root_for_rules())})
    except (OSError, series_fold.SeriesError):
        return jsonify({"notices": []})


@app.route("/api/series-fold/<action>", methods=["POST"])
def api_series_fold_action(action):
    """POST {id}：undo（删掉自动建的规则，同样的条件以后不再自动建）、accept（按建议建规则）、dismiss（关掉提示）。
    返回 {ok, notices}；没有这条、规则建不成回 400 带原因。"""
    from core import series_fold
    data = request.get_json(silent=True)
    nid = data.get("id") if isinstance(data, dict) else None
    if action not in ("undo", "accept", "dismiss") or not isinstance(nid, str) or not re.fullmatch(r"[0-9a-f]{12}", nid):
        return jsonify(error="要给提示的 id"), 400
    root = _vault_root_for_rules()
    try:
        if action == "undo":
            series_fold.undo(nid, root)
        elif action == "accept":
            series_fold.accept(nid, root)
        else:
            series_fold.dismiss(nid)
    except series_fold.SeriesError as e:
        return jsonify(error=str(e)), 400
    except OSError as e:
        return jsonify(error=f"读写文件出错：{e.strerror or e}"), 500
    try:
        return jsonify({"ok": True, "notices": series_fold.notices(root)})
    except (OSError, series_fold.SeriesError) as e:
        return jsonify(ok=True, notices=[], error=f"已改好，提示没取到：{e}")


@app.route("/api/agent", methods=["GET", "PUT"])
def api_agent():
    """智能体的名字：GET {name, default, max}；PUT {name} 改名（写 Spark/.agent.json，所有设备共用）。"""
    from core import agent_profile
    if request.method == "PUT":
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="要给 name"), 400
        try:
            agent_profile.set_name(data.get("name"))
        except agent_profile.ProfileError as e:
            return jsonify(error=str(e)), 400
    return jsonify({"name": agent_profile.load_name(), "default": agent_profile.DEFAULT_NAME,
                    "max": agent_profile.NAME_MAX})


@app.route("/api/icons/candidates", methods=["POST"])
def api_icon_candidates():
    """来源图标的三个候选：体 {rel}，回 {items:[{id, png(data URI), svg}]}。没装 Pillow 回 503，rel 不在来源列表回 400。"""
    from core.agent_ops import icons
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(icons.candidates_json(data.get("rel")))
    except icons.IconError as e:
        return jsonify(error=str(e)), e.status


@app.route("/api/agent/cannot", methods=["GET", "DELETE"])
def api_agent_cannot():
    """智能体做不到的清单（core/agent_cannot）：GET {items: [...]}；DELETE 清空，回 {ok, removed}。"""
    from core import agent_cannot
    try:
        if request.method == "DELETE":
            return jsonify({"ok": True, "removed": agent_cannot.clear()})
        return jsonify({"items": sorted(agent_cannot.load(), key=lambda x: -(x.get("at") or 0))})
    except agent_cannot.CannotError as e:
        return jsonify(error=str(e)), e.status


@app.route("/api/agent/cannot/<item_id>", methods=["DELETE"])
def api_agent_cannot_item(item_id):
    from core import agent_cannot
    try:
        if not agent_cannot.remove(item_id):
            return jsonify(error="没有这一条"), 404
    except agent_cannot.CannotError as e:
        return jsonify(error=str(e)), e.status
    return jsonify({"ok": True})


@app.route("/spark")
def spark_page():
    """和智能体对话的页面（Mac 的浮层用 WebPane 加载它）。接口是 /api/tags/organize/*（core/tag_organize.py）；
    顶栏：名字（点开菜单里改名）、以前的对话（菜单，最下面是「清除这段」）、新对话、关闭（只在 Mac 外壳里显示）；
    卡片能执行、撤销。没有阅读页的顶栏，配色、字体跟阅读页一样（read-prefs）。"""
    from core import agent_profile
    sr = html.escape(request.script_root)
    name = html.escape(agent_profile.load_name())
    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="reader spark-page">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{name} — Spark</title>
<link rel="icon" href="/static/icon.png" />
<link rel="stylesheet" href="/static/common/read-prefs.css" />
<link rel="stylesheet" href="{sr}/static/reader.css" />
<link rel="stylesheet" href="{sr}/static/fold.css" />
<script src="/static/common/read-prefs.js"></script>
<script src="{sr}/static/theme.js"></script>
</head>
<body>
<main class="spark" id="spark" data-base="{sr}">
<header class="spark-head">
<div class="spark-name">
<div class="spark-pop" id="spark-name-pop">
<button type="button" class="spark-name-btn" id="spark-name-btn" aria-haspopup="menu" aria-expanded="false" aria-controls="spark-name-menu"><span id="spark-name">{name}</span><svg class="chev" viewBox="0 0 10 10" width="10" height="10" aria-hidden="true"><path d="M2 3.5l3 3 3-3" stroke="currentColor" stroke-width="1.4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
<div class="spark-menu" id="spark-name-menu" role="menu" hidden>
<button type="button" role="menuitem" id="spark-rename">改名…</button>
</div>
</div>
<form class="spark-rename" id="spark-rename-form" hidden>
<input id="spark-name-input" maxlength="{agent_profile.NAME_MAX}" aria-label="新名字" />
<button type="submit" class="btn">保存</button><button type="button" class="btn quiet" id="spark-rename-cancel">取消</button>
</form>
</div>
<div class="spark-tools">
<div class="spark-pop" id="spark-hist-pop" hidden>
<button type="button" class="btn" id="spark-hist" aria-haspopup="menu" aria-expanded="false" aria-controls="spark-hist-menu">以前的对话<svg class="chev" viewBox="0 0 10 10" width="10" height="10" aria-hidden="true"><path d="M2 3.5l3 3 3-3" stroke="currentColor" stroke-width="1.4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
<div class="spark-menu right" id="spark-hist-menu" role="menu" hidden></div>
</div>
<button type="button" class="btn" id="spark-new">新对话</button>
<button type="button" class="spark-close" id="spark-close" aria-label="关闭" title="关闭（Esc）" hidden>
<svg viewBox="0 0 12 12" width="12" height="12" aria-hidden="true"><path d="M2.5 2.5l7 7M9.5 2.5l-7 7" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" fill="none"/></svg>
</button>
</div>
</header>
<div class="spark-log" id="spark-log" aria-live="polite"></div>
<p class="hint" id="spark-msg" role="status"></p>
<form class="spark-form" id="spark-form">
<textarea id="spark-input" rows="2" placeholder="跟 {name} 说要怎么整理，比如：把 a16z 的投资短讯折叠起来" aria-label="跟{name}说"></textarea>
<button type="submit" class="btn" id="spark-send">发送</button>
</form>
</main>
<script src="{sr}/static/spark.js"></script>
</body>
</html>"""


# ---------------------------------------------------------------- 保险箱（core/vault_safe；接口见 docs/方案-保险箱.md §11）
# 密码只走 POST 的 JSON，不进地址；回包、日志里没有密码和密钥。保险箱的回包一律带 Cache-Control: no-store。
# 锁着时只回「已锁」（423），不给标题。

def _vault_safe():
    from core import vault_safe
    return vault_safe


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _vault_json(payload: dict, status: int = 200):
    return _no_store(app.make_response((jsonify(payload), status)))


def _vault_call(fn):
    """调保险箱的一个动作：(结果, None) 或 (None, 错误回包)。给人看的错误原样回；cryptography 没装回固定文案。"""
    try:
        vs = _vault_safe()
    except ImportError:
        return None, _vault_json({"error": "这台电脑缺保险箱要用的加密库（cryptography），先装好再用"}, 500)
    try:
        return fn(vs), None
    except vs.VaultUserError as e:
        return None, _vault_json({"error": e.message, **e.extra}, e.status)
    except ImportError:   # vault_box 是用到时才导入的
        return None, _vault_json({"error": "这台电脑缺保险箱要用的加密库（cryptography），先装好再用"}, 500)
    except OSError as e:   # 不带路径和异常原文
        return None, _vault_json({"error": f"读写笔记库出错：{e.strerror or type(e).__name__}"}, 500)
    except Exception as e:  # noqa: BLE001
        return None, _vault_json({"error": f"保险箱出错了：{type(e).__name__}"}, 500)


def _vault_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@app.route("/api/vault/status")
def api_vault_status():
    """{exists, locked, count, idle_lock_seconds, locks_in?, retry_after?}。不算一次保险箱操作。"""
    out, err = _vault_call(lambda vs: vs.SESSION.status(core_vault.vault_root()))
    return err or _vault_json(out)


@app.route("/api/vault/create", methods=["POST"])
def api_vault_create():
    data = _vault_body()
    _out, err = _vault_call(lambda vs: vs.SESSION.create(core_vault.vault_root(), data.get("password")))
    if err:
        return err
    _changed("edit", "vault")   # .vault.json 要同步
    return _vault_json({"ok": True, "locked": False})


@app.route("/api/vault/unlock", methods=["POST"])
def api_vault_unlock():
    data = _vault_body()
    _out, err = _vault_call(lambda vs: vs.SESSION.unlock(core_vault.vault_root(), data.get("password")))
    return err or _vault_json({"ok": True, "locked": False})


@app.route("/api/vault/lock", methods=["POST"])
def api_vault_lock():
    _out, err = _vault_call(lambda vs: vs.SESSION.lock())
    return err or _vault_json({"ok": True, "locked": True})


@app.route("/api/vault/password", methods=["POST"])
def api_vault_password():
    data = _vault_body()
    _out, err = _vault_call(lambda vs: vs.SESSION.change_password(core_vault.vault_root(), data.get("old"),
                                                                  data.get("new")))
    if err:
        return err
    _changed("edit", "vault")
    return _vault_json({"ok": True})


@app.route("/api/vault/items")
def api_vault_items():
    """解锁后：{items: [{id, title, date, source, kind, path, url, added_at, size, page}]}；锁着回 423「保险箱已锁，先解锁」。"""
    root = core_vault.vault_root()

    def run(vs):
        with vs.SESSION.using(root) as key:
            return vs.list_items(root, key)
    items, err = _vault_call(run)
    if err:
        return err
    for it in items:
        it["page"] = f"{request.script_root}/vault/{it['id']}/"
    return _vault_json({"items": items})


@app.route("/api/vault/item")
def api_vault_item():
    """一篇：{id, title, date, source, kind, path, url, added_at, markdown, attachments: [文件名]}。"""
    root = core_vault.vault_root()
    fid = request.args.get("id") or ""

    def run(vs):
        with vs.SESSION.using(root) as key:
            item = vs.read_item(root, key, fid)
        meta = {k: item.get(k) or "" for k in ("title", "date", "source", "kind", "path", "url", "added_at")}
        return {"id": fid, **meta, "markdown": vs.markdown_of(item),
                "attachments": [f["path"].rsplit("/", 1)[-1] for f in item["files"][1:]]}
    out, err = _vault_call(run)
    return err or _vault_json(out)


@app.route("/api/vault/put", methods=["POST"])
def api_vault_put():
    """放进：{path（相对 Spark/，同 /api/delete）} → {ok, id, title, warnings}。"""
    root = core_vault.vault_root()
    rel = _vault_body().get("path")
    full = _resolve(rel) if isinstance(rel, str) else None
    if not full or not full.endswith(".md") or not os.path.isfile(full):
        return _vault_json({"error": "找不到这篇文章"}, 404)

    def run(vs):
        with vs.SESSION.using(root) as key, remote_tasks.vault_kinds() as kinds:
            out = vs.put_in(root, key, _vault_rel(full))
        return out, kinds
    res, err = _vault_call(run)
    if err:
        return err
    out, kinds = res
    remote_tasks.notify_written("vault_put", set(kinds) | {"new"})   # 原文移走（remove），密文是新文件
    return _vault_json({"ok": True, **out})


@app.route("/api/vault/take", methods=["POST"])
def api_vault_take():
    """取出：{id} → {ok, path（相对笔记库）, title, url（阅读页）, warnings}。"""
    root = core_vault.vault_root()
    fid = str(_vault_body().get("id") or "")

    def run(vs):
        with vs.SESSION.using(root) as key, remote_tasks.vault_kinds() as kinds:
            out = vs.take_out(root, key, fid)
        return out, kinds
    res, err = _vault_call(run)
    if err:
        return err
    out, kinds = res
    remote_tasks.notify_written("vault_take", set(kinds) | {"new"})
    full = os.path.join(core_vault.vault_root(), *out["path"].split("/"))
    return _vault_json({"ok": True, **out, "url": _link(full)})


@app.route("/api/vault/delete", methods=["POST"])
def api_vault_delete():
    """删掉保险箱里的一篇（密文移进废纸篓）：{id}。要先解锁。"""
    root = core_vault.vault_root()
    fid = str(_vault_body().get("id") or "")

    def run(vs):
        with vs.SESSION.using(root) as key, remote_tasks.vault_kinds() as kinds:
            vs.delete(root, key, fid)
        return kinds
    kinds, err = _vault_call(run)
    if err:
        return err
    remote_tasks.notify_written("vault_delete", kinds)
    return _vault_json({"ok": True})


@app.route("/api/vault/model", methods=["POST"])
def api_vault_model():
    """「重写摘要」「翻译成中文」：{id, action: resummarize | translate, confirm: true} → 任务（查 /api/clips/<任务 id>）。
    没带 confirm: true 回 400 和 need_confirm，不发给模型。"""
    root = core_vault.vault_root()
    data = _vault_body()
    out, err = _vault_call(lambda vs: vs.start_model(root, str(data.get("id") or ""), data.get("action"),
                                                     data.get("confirm")))
    return err or _vault_json(out, 202)


_VAULT_ID_RE = re.compile(r"[0-9a-f]{16}")


@app.route("/vault/<fid>")
def vault_page_noslash(fid: str):
    return _no_store(redirect(f"{request.script_root}/vault/{fid}/"))


@app.route("/vault/<fid>/")
def vault_page(fid: str):
    """保险箱里一篇的阅读页：解密后按普通文章排（不能划线、批注、删除），no-store。锁着只说「已锁」。"""
    root = core_vault.vault_root()
    if not _VAULT_ID_RE.fullmatch(fid):
        abort(404)

    def run(vs):
        with vs.SESSION.using(root) as key:
            return vs.read_item(root, key, fid), vs
    res, err = _vault_call(run)
    crumbs = [("书架", _url("")), ("保险箱", "")]
    if err:
        msg = (err.get_json() or {}).get("error") or "打不开"
        body = f'<h1>保险箱</h1><p class="hint">{html.escape(msg)}</p>'
        return _no_store(app.make_response((_page("保险箱", crumbs, body), err.status_code)))
    item, vs = res
    text = vs.markdown_of(item)
    here = os.path.join(core_vault.vault_root(), *item["path"].split("/")[:-1])
    title, out, heads = _render(text, here, bilingual=None)
    article = (f'<article class="doc" data-path="" data-mtime="" data-api="{request.script_root}/api" '
               f'data-excerptable="false" data-notes="false" data-article="false" data-vault="{fid}">{out}</article>')
    page = _page(title or item.get("title") or "保险箱", crumbs, article, wide='class="pair"' in out,
                 toc=_toc_entries(heads))
    return _no_store(app.make_response(page))


@app.route("/vault/<fid>/attachments/<name>")
def vault_attachment(fid: str, name: str):
    """阅读页里的图片：从包里取（原图已经移进了废纸篓），no-store。"""
    import io
    import mimetypes
    root = core_vault.vault_root()
    if not _VAULT_ID_RE.fullmatch(fid):
        abort(404)

    def run(vs):
        with vs.SESSION.using(root) as key:
            return vs.attachment(vs.read_item(root, key, fid), name)
    hit, err = _vault_call(run)
    if err:
        return err
    if hit is None:
        abort(404)
    path, data = hit
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return _no_store(send_file(io.BytesIO(data), mimetype=mime, max_age=0))


# ---------------------------------------------------------------- 云端文章渲染（POST /api/cloud/render）
# Mac App 从 Spark Cloud 取到公共文章的 Markdown，交到这里排成跟阅读页同一套样式的 HTML（规格 docs 交接：cloud-mac-spec §4、§8）。
# 内容不可信：只渲染，不读写笔记库、不记阅读记录、不进搜索和最新页、不联网、不缓存、不写日志。

CLOUD_RENDER_MAX_BYTES = 2 * 1024 * 1024
CLOUD_IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp"}
CLOUD_IMAGE_SCHEME = "spark-cloud-img:///"
_CLOUD_CTRL_RE = re.compile(r"[\x00-\x20\x7f-\x9f​-‏  ﻿]")
_CLOUD_LINK_RE = re.compile(r"(?:https?://|mailto:)[^\s]", re.I)


def _cloud_url(url: str) -> str:
    """浏览器看到的那个 URL：HTML 实体解一层（输出时会再转义一层，浏览器解回来的正是它），
    去掉空白和控制字符（浏览器解析 scheme 时会忽略 tab、换行）。"""
    return _CLOUD_CTRL_RE.sub("", html.unescape(url or ""))


def _cloud_local_host(u: str) -> bool:
    """链接指向本机（127.x、localhost、::1、0.0.0.0、*.localhost）？按 urllib.parse 解出的主机名判断。
    解析不了的 http(s) 链接也当本机处理（宁可降成文字）。"""
    try:
        host = urllib.parse.urlsplit(u).hostname   # 小写，去掉端口、用户名和 IPv6 的方括号
    except ValueError:
        return True
    if not host:
        return True
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost") or host == "0.0.0.0":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # ipaddress 不认、但浏览器和系统解析器（inet_aton）会当成 IP 的简写：127.1、2130706433、0x7f000001、
        # 017700000001、0x7f.1。最后一段不以字母开头的一律当本机降成文字（同 cloud/processing/policy.py）
        last = host.rsplit(".", 1)[-1]
        return not re.fullmatch(r"[a-z][a-z0-9-]*", last)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def _cloud_path_ok(path: str) -> bool:
    """云端公共库里的相对路径：不能越界、不能是隐藏段。解码到不再变化为止，每一层都要合规。"""
    seen = path
    for _ in range(4):
        if not seen:
            return True
        if "\x00" in seen or "\\" in seen or any(ord(c) < 32 or ord(c) == 127 for c in seen):
            return False
        if seen.startswith("/"):
            return False
        if any(seg == ".." or seg.startswith(".") for seg in seen.split("/")):
            return False
        nxt = urllib.parse.unquote(seen)
        if nxt == seen:
            return True
        seen = nxt
    return False


def _cloud_image_src(url: str, folder: str) -> str | None:
    """相对图片 → spark-cloud-img:///<公共库路径>（每段百分号编码）；不合规返回 None。"""
    u = _cloud_url(url)
    if not u or re.match(r"(?i)^[a-z][a-z0-9+.-]*:", u) or u.startswith(("/", "\\", "#", "?")):
        return None
    if "?" in u or "#" in u:
        return None
    u = "/".join(x for x in u.split("/") if x != ".")   # 「./a.png」的 . 段无害，先去掉（%2e 写法留着，下面照样查）
    if not _cloud_path_ok(u):
        return None
    rel = urllib.parse.unquote(u)
    if not _cloud_path_ok(rel):
        return None
    segs = [x for x in (folder.split("/") + rel.split("/")) if x not in ("", ".")]
    if not segs or not _cloud_path_ok("/".join(segs)):
        return None
    if segs[-1].rsplit(".", 1)[-1].lower() not in CLOUD_IMAGE_EXTS or "." not in segs[-1]:
        return None
    return CLOUD_IMAGE_SCHEME + "/".join(urllib.parse.quote(x, safe="") for x in segs)


class _CloudRenderer(_Renderer):
    """云端文章用的渲染器：原始 HTML 一律转义（escape=True）；链接只留 http、https、mailto 和页内锚点；
    图片只认相对路径的 png/jpg/jpeg/gif/webp，改写成 spark-cloud-img:；外链图片换成指向原地址的普通链接。"""
    folder = ""

    def link(self, text, url, title=None):
        u = _cloud_url(url)
        if not (u.startswith("#") or _CLOUD_LINK_RE.match(u)):
            return text
        if u[:4].lower() == "http" and _cloud_local_host(u):
            return text   # 本机地址（本机服务、其它本机端口）：云端内容不能引人去点   # 不认的写法（javascript:、data:、相对路径…）：去掉 href，只留字
        s = f'<a href="{html.escape(u)}"'
        if title:
            s += f' title="{html.escape(title)}"'
        if u[:4].lower() == "http":
            s += ' target="_blank" rel="noopener noreferrer"'
        return s + ">" + text + "</a>"

    def image(self, text, url, title=None):
        alt = html.escape(html.unescape(re.sub(r"<[^>]*>", "", text)))
        u = _cloud_url(url)
        if re.match(r"(?i)https?://[^\s]", u):   # 外链图片不加载：换成指向原地址的普通链接
            return self.link(alt or html.escape(u), u, title)
        src = _cloud_image_src(url, self.folder)
        if src is None:
            return alt
        s = f'<img src="{html.escape(src)}" alt="{alt}"'
        if title:
            s += f' title="{html.escape(title)}"'
        return s + " />"


def _cloud_markdown(folder: str):
    r = _CloudRenderer(escape=True)
    r.folder = folder
    return mistune.create_markdown(renderer=r, plugins=["table", "strikethrough", "url", _mark_plugin])


def _cloud_page(markdown: str, path: str) -> str:
    folder = "/".join(path.split("/")[:-1]) if path else ""
    title, body, heads = _render(markdown, None, bilingual=None,
                                 date_hint=_entry_label(path.rsplit("/", 1)[-1])[0] if path else "",
                                 md=_cloud_markdown(folder))
    lang_attr = ' lang="en"' if body_language(body) == "en" else ""
    article = f'<article class="doc"{lang_attr} data-notes="false" data-excerptable="false" data-article="false">{body}</article>'
    crumbs = [(x, "") for x in path.split("/")] if path else []
    if crumbs and crumbs[-1][0].endswith(".md"):
        crumbs[-1] = (crumbs[-1][0][:-3], "")
    name = path.rsplit("/", 1)[-1][:-3] if path.endswith(".md") else ""
    # 响应头之外页面里再写一份 CSP（loadHTMLString 的页面不一定带响应头）；meta 不支持 frame-ancestors，去掉
    csp = web_guard.build_csp(_APP_CSP, _csp_for_path("/api/cloud/render"), {"frame-ancestors": None})
    meta = f'\n<meta http-equiv="Content-Security-Policy" content="{html.escape(csp)}" />'
    return _page(title or name or "云端文章", crumbs, article, wide='class="pair' in body,
                 toc=_toc_entries(heads), cloud=True, csp_meta=meta)


def _cloud_error(msg: str, status: int):
    resp = jsonify({"error": msg})
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/cloud/render", methods=["POST"])
def api_cloud_render():
    """请求 {"markdown": str, "path": str}（path 是云端公共库里的相对路径，只用来算图片的文件夹，可以空）。
    只接受本机（Host、Origin 由 core/web_guard 管，这里再认 remote_addr）。不写日志：不往 logger 里放任何正文。"""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return _cloud_error("只接受本机访问", 403)
    length = request.content_length
    if length is not None and length > CLOUD_RENDER_MAX_BYTES:
        return _cloud_error("请求体太大", 413)
    raw = request.stream.read(CLOUD_RENDER_MAX_BYTES + 1)
    if len(raw) > CLOUD_RENDER_MAX_BYTES:
        return _cloud_error("请求体太大", 413)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):   # 「[」堆几十万层会让 json 递归爆栈
        return _cloud_error("请求体不是 JSON", 400)
    if not isinstance(data, dict) or not isinstance(data.get("markdown"), str):
        return _cloud_error("markdown 必须是字符串", 400)
    path = data.get("path", "")
    if path is None:
        path = ""
    if not isinstance(path, str) or len(path) > 1024 or not _cloud_path_ok(path):
        return _cloud_error("path 不合规", 400)
    try:
        page = _cloud_page(data["markdown"], path)
    except RecursionError:   # 嵌套太深（几十万个「[」）：算请求不合规，不写日志、不出堆栈
        return _cloud_error("嵌套太深", 400)
    except Exception:   # 不把正文写进日志，也不把异常细节回给调用方
        return _cloud_error("渲染失败", 500)
    resp = app.make_response(page)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    return resp


if __name__ == "__main__":
    from core import github_sync, vault_events   # 单独跑时也登记「笔记库变了」的订阅方（同 spark.py）
    github_sync.subscribe_vault_events()
    vault_events.start()
    app.run("127.0.0.1", 8766, debug=False, threaded=True)
