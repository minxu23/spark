"""博客页面杂项的清理（core/sources._trim_blog_chrome 和 _trim_markdown_chrome）。
样例取自 2026-12-03 按 HN 热门博客 92 个源各抓两篇时看到的真实写法（文字改短了）。"""
from unittest import mock

from core import sources

BODY = ["This is the first real paragraph of the article, long enough to be body text.",
        "A second paragraph keeps going with the argument and ends with a full stop.",
        "A third paragraph closes the piece and also ends properly."]


def _md(*blocks):
    return "\n\n".join(blocks)


def test_开头的站名和日期行去掉_去完再去重复的标题():
    md = _md("[Fabien Sanglard - WEBSITE](https://fabiensanglard.net/)", "Aug 21, 2026", "My agent.md", *BODY)
    assert sources._trim_markdown_chrome(md, "My agent.md") == _md(*BODY)
    for line in ("Posted on Nov 30 2026", "by kqr, published 2026-12-01", "Tuesday, January 5th 2021",
                 "November 10, 2026 at 19:25 Tags [Lean](https://e.net/tag/lean)", "### July 2026"):
        assert sources._trim_markdown_chrome(_md(line, *BODY), "x") == _md(*BODY), line


def test_正文里按日期分节的小标题不动():
    md = _md("Let's look at a quick timeline of the major announcements over the year.",
             "### June 26, 2026", "OpenAI announced a model.", "### June 30, 2026", "Anthropic announced a model.")
    assert sources._trim_markdown_chrome(md, "x") == md


def test_开头只有短名字没有日期不切():
    md = _md("## Short Heading", *BODY)
    assert sources._trim_markdown_chrome(md, "x") == md


def test_末尾相关文章和转载声明去掉_脚注留着():
    md = _md(*BODY, "## Related posts", "- [Old post](https://www.johndcook.com/blog/old/)",
             "[1] An odd prime number p is defined to be regular if it does not divide the class number.",
             "The post [Regular primes](https://www.johndcook.com/blog/x/) first appeared on [John D. Cook](https://www.johndcook.com/blog).")
    assert sources._trim_markdown_chrome(md, "x") == _md(
        *BODY, "[1] An odd prime number p is defined to be regular if it does not divide the class number.")


def test_评论区比正文还长也切_超过三分之二不切():
    comments = [f"#{i} Reader said: a comment that is moderately long but still a comment." for i in range(8)]
    md = _md(*BODY * 4, "## Buy me a coffee?", "Thank you for visiting my blog!", "## Share this post",
             "Hacker News", *comments, "© 2012- by Miguel Grinberg. All rights reserved.")
    assert sources._trim_markdown_chrome(md, "x") == _md(*BODY * 4)
    huge = [f"#{i} " + ("a comment " * 30).strip() for i in range(10)]
    short = _md(BODY[0], BODY[1], "## Comments", *huge)
    assert sources._trim_markdown_chrome(short, "x") == short, "切掉的超过 65%：多半是判断错了，不切"


def test_页脚标记在前半篇不切():
    md = _md(BODY[0], "## Comments", *BODY, *BODY, *BODY)
    assert sources._trim_markdown_chrome(md, "x") == md


def test_带permalink的页脚标题也认():
    md = _md(*BODY, *BODY, "## Upcoming appearances ([permalink](https://pluralistic.net/x/#upcoming))",
             "- Oxford: Symposium, Dec 8", "ISSN: 3066-764X")
    assert sources._trim_markdown_chrome(md, "x") == _md(*BODY, *BODY)


def test_中间零散的订阅按钮和视频占位去掉_后面的正文留着():
    md = _md(BODY[0], "Your browser does not support the video tag.", BODY[1],
             "[Subscribe now](https://garymarcus.substack.com/subscribe?)", "P.S. One more real paragraph at the end.")
    assert sources._trim_markdown_chrome(md, "x") == _md(BODY[0], BODY[1], "P.S. One more real paragraph at the end.")


def test_内嵌svg源码去掉():
    md = _md(BODY[0], '<?xml version="1.0" standalone="no"?> <!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN">', BODY[1])
    assert sources._trim_markdown_chrome(md, "x") == _md(BODY[0], BODY[1])


def test_结尾的ReadMore和分隔线去掉():
    md = _md(*BODY, "---", "[Read more](https://www.construction-physics.com/p/x)")
    assert sources._trim_markdown_chrome(md, "x") == _md(*BODY)
    md2 = _md(*BODY, "[(Continue reading the full article on the web.)](https://entropicthoughts.com/x)")
    assert sources._trim_markdown_chrome(md2, "x") == _md(*BODY)


def test_末尾有代码块时不切页脚_开头照去():
    md = _md("Aug 21, 2026", *BODY, "## Comments", "```\ncode\n```")
    assert sources._trim_markdown_chrome(md, "x") == _md(*BODY, "## Comments", "```\ncode\n```")


def test_小标题锚点链接里的井号去掉():
    md = _md(BODY[0], "### [#Strap options](https://repebble.com/blog/x#strap-options)", BODY[1])
    assert sources._trim_markdown_chrome(md, "x") == _md(BODY[0], "### Strap options", BODY[1]), \
        "整行是本页锚点链接的小标题：只留文字"


def test_段落版要传blog才按同样的规则():
    paras = [(0.0, t) for t in ("Nov 25, 2026", *BODY, "**Comments**")]
    assert sources._trim_page_chrome(paras, "x", blog=True) == [(0.0, t) for t in BODY]
    assert sources._trim_page_chrome(paras, "x") == paras


def test_双括号的继续阅读也算节选():
    assert sources._is_feed_excerpt([(0.0, BODY[0]), (0.0, "[(Continue reading the full article on the web.)]")])


def test_赞助帖不列进订阅条目():
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>DF</title>
    <item><title>[Sponsor] Ivy: The To-do List That Ends</title><link>https://df.net/1</link><guid>1</guid>
      <description>Ad text.</description></item>
    <item><title>A real post</title><link>https://df.net/2</link><guid>2</guid><description>Body.</description></item>
    </channel></rss>"""
    with mock.patch.object(sources, "_http_get", return_value=feed):
        got = sources.fetch_rss_playlist("https://df.net/feed")
    assert [e["title"] for e in got["entries"]] == ["A real post"]


def test_格式规整_锚点小标题_加粗小标题_脚注回跳_段末空格():
    md = _md("## [First Day](https://overreacted.io/x/#first-day)", "### **Sponsors**",
             "A footnote line. [↩](https://righto.com/x.html#fnref:a)", "Paragraph with a trailing break.  ",
             "```\n## [not](x#y) [↩](a#b)  \n```")
    assert sources._trim_markdown_chrome(md, "x") == _md(
        "## First Day", "### Sponsors", "A footnote line.", "Paragraph with a trailing break.",
        "```\n## [not](x#y) [↩](a#b)  \n```")


def test_格式规整_粗体跨行的小标题拆开():
    md = _md(BODY[0], "**Blowback  \n**For whatever reason, the decision came quickly and without notice.")
    assert sources._trim_markdown_chrome(md, "x") == _md(
        BODY[0], "**Blowback**", "For whatever reason, the decision came quickly and without notice.")


def test_格式规整_指向别处的小标题链接留着():
    md = _md("## [A real link](https://example.com/page)", BODY[0])
    assert sources._trim_markdown_chrome(md, "x") == md


# ---- 第一轮审查退回的情形（集成会话 2026-12-04）。B 是够长的正文段

B = "This is a long enough body paragraph that talks about something real in the article body. " * 2


def _blog(*texts, title="x"):
    return [t for _, t in sources._trim_page_chrome([(0.0, t) for t in texts], title, blog=True)]


def test_必修1_正文中段的版权说明不当页脚():
    paras = [B, B, B, "© 2023 Reuters / John Smith", B, B, B]
    assert _blog(*paras) == paras


def test_必修1_PDF每页的版权行不切_PDF文字也不走博客规则():
    pages = []
    for _ in range(10):
        pages += [B, B, "© 2024 IEEE"]
    assert _blog(*pages) == pages[:-1], "最多去掉全文最后那一行版权"
    md = "\n\n".join(p.strip() for p in pages)
    assert sources._trim_markdown_chrome(md, "x", blog=False) == md


def test_必修2_普通小节标题不当页脚():
    style = [B, "**Naming**", B, B, "**Comments**", "Write comments that explain why, not what.", B, "**Formatting**", B]
    assert _blog(*style) == style
    for paras in ([B, B, "**Subscribe to the event stream**", "Call client.subscribe() and pass a handler.", B, B],
                  [B, B, B, "**3 responses to the critics**", B, B],
                  [B, B, B, "**Like this**", "Do it like this: x = 1.", B]):
        assert _blog(*paras) == paras, paras[2:4]


def test_必修3_段落那条路不跑博客规则_读缓存时不会再切():
    paras = [(0.0, t) for t in ("Nov 25, 2026", B, B, "**Related posts**", "- a", "- b")]
    assert sources._trim_page_chrome(paras, "x") == paras, "默认（段落、缓存、PDF）只去重复标题和订阅框"
    once = sources._trim_page_chrome(paras, "x", blog=True)
    assert [t for _, t in once] == [B, B]
    assert sources._trim_page_chrome(once, "x", blog=True) == once


def test_应修_if_you_found_this_正文不当页脚():
    paras = [B, B, B, "If you found this confusing, here is a simpler way to think about it: a queue is a line.", B, B]
    assert _blog(*paras) == paras


def test_应修_月份前缀_列表项_中文短句不当日期行或名字行():
    for paras in (["**Marathon 2024 recap**", B, B], ["My Novel 2024 Plan", B, B],
                  ["**Key facts**", "- Launch: March 2025", B, B], ["背景介绍", "2025-01-01 版本更新：修复登录问题", B, B]):
        assert _blog(*paras) == paras, paras[:2]


def test_应修_pre里的XML代码在Markdown里是代码块_不删():
    md = "\n\n".join([B.strip(), '```xml\n<?xml version="1.0"?>\n<config><a/></config>\n```', B.strip()])
    assert sources._trim_markdown_chrome(md, "x") == md


def test_弱标记在最后几段_后面都是短行才切():
    assert _blog(B, B, B, B, "## Comments") == [B, B, B, B]
    assert _blog(B, B, B, B, "## Comments", "[View Comments](https://m.sdf.org/1) [Reply](https://m.sdf.org/2)",
                 'Click on "View Comments" to see the comments.') == [B, B, B, B]
    assert _blog(B, B, B, B, "Copyright © Marcin Wichary") == [B, B, B, B]


def test_格式规整重复跑结果不变():
    md = "\n\n".join(["## [First Day](https://o.io/x/#first-day)", "**Blowback  \n**For whatever reason, it happened.",
                      "A note. [↩](https://r.com/x#fnref:a)", "```\n## [#1](x#y)  \n\n\n```", B + "  "])
    once = sources._trim_markdown_chrome(md, "x")
    assert sources._trim_markdown_chrome(once, "x") == once
    assert "```\n## [#1](x#y)  \n\n\n```" in once, "代码块原样不动"


def test_第二轮_Markdown转换丢字退回段落文字时不跑博客规则():
    xml = '<?xml version="1.0"?> <config><a/></config>'
    body = {"html": "<p>x</p>", "paragraphs": [(0.0, B), (0.0, xml), (0.0, B)], "base": ""}
    with mock.patch.object(sources, "markdown_lost_text", return_value=True):
        md, _ = sources._body_markdown(body, "x")
    assert not sources._markdown_is_web(body)
    assert xml in sources._trim_markdown_chrome(md, "x", blog=sources._markdown_is_web(body))
    assert sources._markdown_is_web({"html": "<p>x</p>"}) and not sources._markdown_is_web({"paragraphs": []})


def test_第二轮_指向别的页面锚点的小标题链接留着():
    keep = "## [Docs](https://example.com/docs#install)"
    assert sources._trim_markdown_chrome("\n\n".join([keep, B.strip()]), "x").startswith(keep)
    assert sources._trim_markdown_chrome("\n\n".join(["### [#Install](https://e.com/x#setup)", B.strip()]), "x") \
        .startswith("### Install"), "链接文字以 # 开头：是本页锚点"


def test_结尾只有日期的一行去掉_正文里的日期句子留着():
    assert _blog(B, B, "November 6, 2026") == [B, B]
    assert _blog(B, B, "Updated on 2026-11-06") == [B, B]
    keep = [B, B, "We shipped it on November 6, 2026 after a long beta."]
    assert _blog(*keep) == keep
