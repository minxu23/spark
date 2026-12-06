"""POST /read/api/cloud/render：云端文章（不可信）排成阅读页同一套样式的 HTML。
只读：不碰笔记库；输出里没有可执行内容；只接受本机。"""

import json
import os
import re
import urllib.parse
from html.parser import HTMLParser

import pytest

os.environ.setdefault("SPARK_NO_BROWSER", "1")

import spark
from werkzeug.test import Client

URL = "/read/api/cloud/render"
PATH = "信息/订阅/20261201_x.md"
HOST = {"Host": "127.0.0.1:8760"}


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "vault"))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    show = tmp_path / "vault" / "Spark" / "某篇"
    show.mkdir(parents=True)
    (show / "某篇.md").write_text("# 某篇\n\n正文\n", encoding="utf-8")
    (tmp_path / "home").mkdir()
    return tmp_path


def _post(markdown, path=PATH, **kw):
    body = kw.pop("body", None)
    if body is None:
        body = json.dumps({"markdown": markdown, "path": path})
    kw.setdefault("headers", dict(HOST))
    kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
    return Client(spark.application).post(URL, data=body, content_type="application/json", **kw)


def _page(markdown, path=PATH):
    r = _post(markdown, path)
    assert r.status_code == 200, r.get_data(as_text=True)[:200]
    return r.get_data(as_text=True)


class _Scan(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs = [], []   # attrs: (tag, name, value)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [(tag, k, v or "") for k, v in attrs]
    handle_startendtag = handle_starttag


def _scan(page: str) -> _Scan:
    s = _Scan()
    s.feed(page)
    return s


BAD_SCHEME = re.compile(r"^(javascript|vbscript|data|file):", re.I)


def assert_safe(page: str) -> None:
    """按真正的标签和属性查（转义后的文字里出现 onerror= 没关系）。"""
    s = _scan(page)
    for tag in ("iframe", "object", "embed", "base", "frame", "applet", "form", "svg"):
        assert tag not in s.tags, tag
    for tag, k, v in s.attrs:
        assert not re.match(r"on\w+", k, re.I), (tag, k)
        assert k.lower() != "srcdoc"
        if k in ("href", "src", "xlink:href", "action", "formaction", "poster"):
            assert not BAD_SCHEME.match(re.sub(r"[\x00-\x20]", "", v)), (tag, k, v)
        if k == "style":
            assert not re.search(r"expression|url\(|javascript:", v, re.I), v
        if tag == "meta" and k == "http-equiv":
            assert v == "Content-Security-Policy", v   # 只许页面自带的那条 CSP
    # <script>：只允许本站脚本，不许内联
    assert not re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", page, re.I)
    for tag, k, v in s.attrs:
        if tag == "script" and k == "src":
            assert v.startswith(("/static/", "/read/static/")), v
        if tag == "img" and k == "src":
            assert v.startswith("spark-cloud-img:///"), v


# ---------------------------------------------------------------- 正常文章

def test_正常文章_标题正文_无动作按钮和写本机的脚本(vault):
    page = _page("# 标题一\n\n正文第一段。\n\n## 小节\n\n- 甲\n- 乙\n")
    assert "<h1" in page and "标题一" in page and "正文第一段。" in page
    assert "<title>标题一" in page
    for bad in ("later.js", "related.js", "reader.js", "paper-read.js", "/settings", 'href="/"', 'id="aa"'):
        assert bad not in page, bad
    srcs = [v for t, k, v in _scan(page).attrs if t == "script" and k == "src"]
    assert srcs and all(v.startswith(("/static/", "/read/static/")) for v in srcs)
    assert_safe(page)


def test_双语对照排成_pair(vault):
    md = "# T\n\n" + "".join(f"English paragraph number {i} is here.\n\n> 第{i}段中文译文。\n\n" for i in range(4))
    page = _page(md)
    assert page.count('<div class="pair">') == 4 and 'class="orig"' in page and 'class="tr"' in page


def test_元信息折叠_wikilink是纯文字(vault):
    md = '---\n节目: "[[某篇]]"\n链接: "https://example.com/v"\n---\n\n# T\n\n见 [[某篇]] 和 [[某篇|别名]]。\n'
    page = _page(md)
    assert 'class="docmeta"' in page
    assert "某篇" in page and "别名" in page
    assert "/read/f/" not in page and "[[" not in page


def test_相对图片改写成_spark_cloud_img(vault):
    page = _page("![图](attachments/a.png)\n\n![B](./attachments/b%20c.JPG)\n\n![w](attachments/中文.webp)")
    base = "spark-cloud-img:///%E4%BF%A1%E6%81%AF/%E8%AE%A2%E9%98%85/attachments/"
    assert f'src="{base}a.png"' in page
    assert f'src="{base}b%20c.JPG"' in page
    assert f'src="{base}%E4%B8%AD%E6%96%87.webp"' in page
    assert_safe(page)


def test_path为空_图片按库根拼(vault):
    assert 'src="spark-cloud-img:///a/b.png"' in _page("![x](a/b.png)", path="")


# ---------------------------------------------------------------- 恶意 Markdown

EVIL = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "[x](javascript:alert(1))",
    "[x](JaVaScRiPt:alert(1))",
    "[x](java\tscript:alert(1))",
    "[x](&#106;avascript:alert(1))",
    "[x](&#x6A;avascript:alert(1))",
    "[x](<java\nscript:alert(1)>)",
    "[x]( javascript:alert(1))",
    "[x](vbscript:msgbox(1))",
    "[x](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)",
    "[x](file:///etc/passwd)",
    "[x](//evil.example/x)",
    "<javascript:alert(1)>",
    "[x][r]\n\n[r]: javascript:alert(1)",
    "<iframe src=\"https://evil.example\"></iframe>",
    "<object data=\"x.swf\"></object>",
    "<embed src=\"x.swf\">",
    "<svg onload=alert(1)></svg>",
    "![](javascript:alert(1))",
    "![](data:image/png;base64,iVBORw0KGgo=)",
    "![](https://evil.example/a.png)",
    "![](http://evil.example/a.png)",
    "![](../../../etc/x.png)",
    "![](.hidden/a.png)",
    "![](a/%2e%2e/%2e%2e/x.png)",
    "![](a/%252e%252e/x.png)",
    "![](/abs/x.png)",
    "![](a.svg)",
    "![x\" onerror=\"alert(1)](a.png)",
    "![](a.png \"t\" onerror=alert(1))",
    "[x](https://a.example \"t\" onclick=alert(1))",
    "<base href=\"https://evil.example/\">",
    "<meta http-equiv=\"refresh\" content=\"0;url=https://evil.example\">",
    "<a href=\"javascript:alert(1)\">x</a>",
    "<div style=\"background:url(javascript:alert(1))\">x</div>",
    "<p style=\"width:expression(alert(1))\">x</p>",
    "```x\" onclick=\"alert(1)\ncode\n```",
    "| a | b |\n|:-:|--|\n| <script>alert(1)</script> | x |",
    "---\ntitle: x\" onmouseover=\"alert(1)\n链接: \"javascript:alert(1)\"\n---\n\n# T",
    "# <script>alert(1)</script>",
    "$\\href{javascript:alert(1)}{x}$ and $$<script>alert(1)</script>$$",
    "==<img src=x onerror=alert(1)>==[^note-1]\n\n[^note-1]: \"><script>alert(1)</script>",
]


@pytest.mark.parametrize("md", EVIL)
def test_恶意内容没有可执行输出(vault, md):
    assert_safe(_page(md))


def test_具体改写结果(vault):
    page = _page("[a](javascript:alert(1)) [b](JaVaScRiPt:x) [c](&#106;avascript:x) [d](java\tscript:x) "
                 "[ok](https://ok.example/p?a=1&b=2) [m](mailto:a@b.example) [h](#sec)\n\n"
                 "![](https://evil.example/a.png)\n\n![](data:image/png;base64,AA==)\n\n![](../x.png) ![](.h/a.png)")
    assert_safe(page)
    hrefs = [v for t, k, v in _scan(page).attrs if t == "a" and k == "href"]
    assert "https://ok.example/p?a=1&b=2" in hrefs and "mailto:a@b.example" in hrefs and "#sec" in hrefs
    assert not any(h.lower().startswith(("javascript", "data", "vbscript")) for h in hrefs)
    assert "https://evil.example/a.png" in hrefs   # 外链图片换成指向原地址的普通链接，不加载
    assert "<img" not in page   # data: 图、越界、点开头的图都去掉


def test_原始html是转义文字(vault):
    page = _page("<script>alert(1)</script>\n\n文中 <img src=x onerror=alert(1)> 末")
    assert "&lt;script&gt;" in page and "&lt;img src=x onerror=alert(1)&gt;" in page


# ---------------------------------------------------------------- 请求检查

def test_非本机remote_addr拒绝(vault):
    assert _post("# x", environ_base={"REMOTE_ADDR": "10.0.0.5"}).status_code == 403
    for ok in ("127.0.0.1", "::1"):
        assert _post("# x", environ_base={"REMOTE_ADDR": ok}).status_code == 200


def test_host非本机拒绝(vault):
    assert _post("# x", headers={"Host": "evil.example:8760"}).status_code == 403


def test_跨站origin拒绝_同源放行(vault):
    assert _post("# x", headers={**HOST, "Origin": "https://evil.example"}).status_code == 403
    assert _post("# x", headers={**HOST, "Origin": "null"}).status_code == 403
    assert _post("# x", headers={**HOST, "Origin": "http://127.0.0.1:8760"}).status_code == 200


def test_超过2MB是413_刚好不超过放行(vault):
    big = json.dumps({"markdown": "a" * (2 * 1024 * 1024 + 10), "path": ""})
    assert _post("", body=big).status_code == 413
    ok = json.dumps({"markdown": "a" * 1024 * 1024, "path": ""})
    assert _post("", body=ok).status_code == 200


@pytest.mark.parametrize("body", [
    {"markdown": 5, "path": ""}, {"markdown": None}, {"markdown": ["x"]}, {"path": "a.md"}, ["x"], "x",
])
def test_markdown非字符串是400(vault, body):
    assert _post("", body=json.dumps(body)).status_code == 400


def test_请求体不是json是400(vault):
    assert _post("", body="{oops").status_code == 400
    assert _post("", body=b"\xff\xfe").status_code == 400


@pytest.mark.parametrize("path", [
    "../a.md", "a/../b.md", "/a/b.md", "a/.hidden/b.md", ".x/b.md", "a\\b.md", "a\x00b.md",
    "a/%2e%2e/b.md", "%2e%2e/b.md", "a/%2Ehidden/b.md", "a%5Cb.md", "a%00b.md", "%252e%252e/b.md", "a/./b.md",
    "%2Fetc/x.md",
])
def test_path越界是400(vault, path):
    assert _post("# x", path=path).status_code == 400


def test_path类型不对是400_空和缺省可以(vault):
    assert _post("", body=json.dumps({"markdown": "x", "path": 5})).status_code == 400
    assert _post("", body=json.dumps({"markdown": "x", "path": None})).status_code == 200
    assert _post("", body=json.dumps({"markdown": "x"})).status_code == 200


# ---------------------------------------------------------------- 不读写笔记库

def _tree(root):
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(d, n)
            st = os.stat(p)
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns)
    return out


def test_不读写笔记库_目录树不变(vault):
    before_v, before_h = _tree(vault / "vault"), _tree(vault / "home")
    _page('---\n节目: "[[某篇]]"\n---\n\n# T\n\n[[某篇]] ![](a.png) 正文\n')
    _post("# x", path="../bad")
    _post("", body="{")
    assert before_v   # 笔记库里真有东西
    assert _tree(vault / "vault") == before_v and _tree(vault / "home") == before_h


def test_wikilink即使笔记库有这篇也是纯文字(vault):
    page = _page("看 [[某篇]] 和 [[某篇#节|别名]]")
    assert "某篇" in page and "别名" in page
    assert not [1 for t, k, v in _scan(page).attrs if t == "a"]


# ---------------------------------------------------------------- 响应头、日志

def test_csp和缓存头(vault):
    r = _post("# x")
    csp = r.headers["Content-Security-Policy"]
    d = dict(x.strip().split(" ", 1) for x in csp.split(";") if x.strip())
    assert d["script-src"] == "'self'"
    assert set(d["img-src"].split()) == {"spark-cloud-img:", "'self'"}
    assert d["object-src"] == "'none'" and d["frame-src"] == "'none'" and d["base-uri"] == "'none'"
    assert "unsafe-eval" not in csp
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["Content-Type"].startswith("text/html")


def test_错误响应也不缓存(vault):
    r = _post("# x", environ_base={"REMOTE_ADDR": "10.0.0.5"})
    assert r.status_code == 403 and r.headers["Cache-Control"] == "no-store"
    assert _post("", body="{").headers["Cache-Control"] == "no-store"


def test_日志里没有正文(vault, caplog):
    import logging
    with caplog.at_level(logging.DEBUG):
        _page("# 秘密标题XYZ\n\n秘密正文XYZ")
        _post("", body=json.dumps({"markdown": 1, "path": "XYZ"}))
    assert "XYZ" not in caplog.text


# ---------------------------------------------------------------- Opus 复核后补的

def test_wikilink和方括号堆不是平方级耗时(vault):
    import time
    for md in ("[[" * 20000, "[" * 20000, "# h\n\n" * 20000):
        t = time.time()
        assert _post(md).status_code == 200
        assert time.time() - t < 5, md[:6]   # 改前：27 秒、7 秒、85 秒（5 万个标题）


def _old_ids(slugs, reserved):
    used, out = set(reserved), []
    for base in slugs:
        hid, n = base, 2
        while hid in used:
            hid, n = f"{base}-{n}", n + 1
        used.add(hid)
        out.append(hid)
    return out


@pytest.mark.parametrize("titles", [
    ["a", "a", "a"], ["a", "a-2", "a"], ["a", "a", "a-2", "a", "a-3"], ["a-2", "a", "a", "a"],
    ["aa", "aa", "b", "aa", "b", "b", "aa-2"], ["目录", "toc", "aa", "aa", "main", "main", "main"],
    ["x"] * 30,
])
def test_标题锚点和旧算法逐字节相同(titles):
    from apps.read import server as reader
    out = "".join(f"<h2>{t}</h2>\n" for t in titles)
    got = [h["id"] for h in reader._anchor_headings(out)[1]]
    assert got == _old_ids([reader._slug(t) for t in titles], reader._RESERVED_IDS)


def test_占位符写在正文里不会被换成标签_也不抛异常(vault):
    from apps.read import server as reader
    ph = reader._PH
    cases = [
        "[x](SPARKMATH0X) $a_1^2$",
        "[x](u \"SPARKMATH0X\") $a_1^2$",
        "![SPARKMATH0X](a.png) $a_1^2$",
        "```SPARKMATH0X\ncode\n```\n$a_1^2$",
        "SPARKMATH99X SPARKNOTE7X\n\n$a_1^2$ ==a==[^note-1]\n\n[^note-1]: n",
        f"SPARKMATH{ph}_99X SPARKNOTE{ph}_7X\n\n$a_1^2$ ==a==[^note-1]\n\n[^note-1]: n",
        f"[x](SPARKNOTE{ph}_1X \"SPARKMATH{ph}_0X\") ![SPARKMATH{ph}_0X](a.png)\n\n$a_1^2$ ==a==[^note-1]\n\n[^note-1]: n",
        f"SPARKMATH{ph}_0X\n\n$$x^2$$",
    ]
    for md in cases:
        page = _page(md)
        assert_safe(page)
        for tag, k, v in _scan(page).attrs:
            assert k in {"href", "src", "alt", "title", "class", "id", "target", "rel", "lang", "name", "content",
                         "http-equiv", "charset", "rel", "type", "data-notes", "data-excerptable", "data-article",
                         "data-note", "data-text", "aria-label", "aria-expanded", "aria-controls", "start", "align",
                         "role", "hidden", "data-theme", "data-font", "viewport"}, (md, tag, k)
    # 正文里带着随机前缀：前缀被去掉，剩下的当普通文字
    page = _page(f"SPARKMATH{ph}_99X\n\n$a_1^2$")
    assert "SPARKMATH_99X" in page and ph not in page
    # 编号越界的占位符（不经过 _render 的直接调用）：原样保留，不抛异常
    assert reader._put_math(f"a SPARKMATH{ph}_5X b", [(False, "x")]) == f"a SPARKMATH{ph}_5X b"
    assert reader._put_notes(f"a SPARKNOTE{ph}_5X b", {1: "n"}) == f"a SPARKNOTE{ph}_5X b"


def test_正常公式和批注占位符仍然换回(vault):
    page = _page("行内 $a_1^2$ 和 ==划线==[^note-1]\n\n$$x^2$$\n\n[^note-1]: 批注")
    assert 'class="math"' in page and "SPARKMATH" not in page and "SPARKNOTE" not in page
    assert 'class="note-ref"' in page


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8760/read/x", "http://localhost/x", "HTTP://LOCALHOST:8760/x", "http://localhost./x",
    "http://[::1]:8760/x", "http://0.0.0.0/x", "http://a.localhost/x", "http://x@127.0.0.1/x", "http://user:pw@LocalHost:1/x",
    "https://127.1/x", "http://127.0.0.2/x", "http://[::ffff:127.0.0.1]/x", "http://foo.LOCALHOST./x", "http://0.0.0.0:80/x",
])
def test_本机地址链接降成纯文字(vault, url):
    page = _page(f"[点我]({url})\n\n![图]({url}/a.png)\n\n---\n链接: \"{url}\"\n")
    assert not [1 for t, k, v in _scan(page).attrs if t == "a" and k == "href" and "127" in v + "localhost" and True
                and _is_local(v)]
    assert "点我" in page


def _is_local(href):
    from apps.read import server as reader
    return reader._cloud_local_host(href)


def test_外网地址链接仍保留(vault):
    page = _page("[a](https://example.com/x) [b](http://notlocalhost.example/) [c](https://localhost.example.com/)")
    hrefs = [v for t, k, v in _scan(page).attrs if t == "a" and k == "href"]
    assert hrefs == ["https://example.com/x", "http://notlocalhost.example/", "https://localhost.example.com/"]


def test_frontmatter里的本机链接也不做链接(vault):
    page = _page('---\n链接: "http://127.0.0.1:8760/read/x"\n---\n\n# T\n')
    assert not [1 for t, k, v in _scan(page).attrs if t == "a"]
    assert "127.0.0.1:8760/read/x" in page


def test_嵌套太深是400_不写堆栈(vault, caplog):
    r = _post("", body="[" * 200000)
    assert r.status_code == 400 and r.headers["Cache-Control"] == "no-store"
    r = _post("[" * 200000 + "x" + "]" * 200000)   # markdown 本身很深
    assert r.status_code in (200, 400) and r.headers["Cache-Control"] == "no-store"
    assert "Traceback" not in caplog.text and "Recursion" not in caplog.text


def test_页面里也有csp_meta_和响应头一致(vault):
    r = _post("# x")
    page = r.get_data(as_text=True)
    metas = [dict(a) for a in re.findall(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', page) and
             [[("content", __import__("html").unescape(c))] for c in
              re.findall(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', page)]]
    assert len(metas) == 1
    meta = metas[0]["content"]
    header = [d for d in r.headers["Content-Security-Policy"].split("; ") if not d.startswith("frame-ancestors")]
    assert meta.split("; ") == header
    assert "frame-ancestors" not in meta
    # meta 在任何样式、脚本之前
    i = page.index("Content-Security-Policy")
    assert i < page.index("<link") and i < page.index("<script") and i < page.index("<title>")


@pytest.mark.parametrize("url", [
    "http://127.1:8760/x", "http://2130706433/x", "http://0x7f000001/x", "http://017700000001/x",
    "http://0x7f.1/x", "http://0177.0.0.1/x", "https://127.1/x", "http://169.254.43518/x",
])
def test_IP简写和整数写法也降成纯文字(vault, url):
    # ipaddress 不认、浏览器会规整成 127.0.0.1 的写法（集成 12-06 指出）：页面里一个 href 都不能留
    from apps.read import server as reader
    assert reader._cloud_local_host(url)
    page = _page(f"[点我]({url})\n\n<{url}>\n")
    assert not [v for t, k, v in _scan(page).attrs if t == "a" and k == "href"], url
    assert "点我" in page


def test_正常域名和公网IP链接仍保留(vault):
    page = _page("[a](https://example.com/x) [b](http://8.8.8.8/x) [c](https://xn--fiq228c.com/) [d](https://a-b.co/)")
    hrefs = [v for t, k, v in _scan(page).attrs if t == "a" and k == "href"]
    assert hrefs == ["https://example.com/x", "http://8.8.8.8/x", "https://xn--fiq228c.com/", "https://a-b.co/"]
