"""F0（决定 9）：手机自己跑的「订阅和单集处理」，纯函数跟电脑端同名逻辑对照。
手机端：Spark/FeedRunner.swift（FeedRunner、EpisodeRunner）、Shared/FeedParser.swift（Feed）。
电脑端：apps/summit2md/pipeline.py、tracking.py，core/sources.py（RSS 解析）。
只比不联网、不调模型、不读写笔记库的函数：Swift 摘出来编成小程序，同一组输入两边各算一遍。
（用 swiftc；没有就跳过。电脑端读 RSS 时把 core.sources._http_get 换成本地字节，不联网。）"""

import os
import time
from datetime import datetime, timezone

import pytest

from apps.summit2md import pipeline, tracking
from core import doctime, sources
from tests.swift_probe import build, decl, needs_swiftc, swift_src, triple

pytestmark = needs_swiftc


@pytest.fixture
def zone():
    old = os.environ.get("TZ")

    def use(name):
        os.environ["TZ"] = name
        time.tzset()
    yield use
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


SOURCES = ["Shared/FeedParser.swift", "Shared/DocTime.swift", "Shared/Fixture.swift", "Shared/SparkError.swift"]


def _upto(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i) + len(end)]


def _main() -> str:
    run = swift_src("Spark/FeedRunner.swift")
    rx = decl(swift_src("Spark/LocalNotes.swift"), "enum RX")
    vid = decl(swift_src("Shared/Captions.swift"), "static func videoID(")
    feed_part = "\n".join([
        triple(run, "static let lengthInstruction"),
        "static let maxChars = 120_000", "static let minBody = 120",
        decl(run, "static func plain("), decl(run, "static func prompt(source:"), decl(run, "static func parseSummary("),
        decl(run, "static func sanitize("), decl(run, "static func render("), decl(run, "static func dayBefore("),
    ])
    ep_part = "\n".join([
        "struct Summary: Sendable { var tldr = \"\", body = \"\"; var guests: [String] = [], topics: [String] = [] }",
        _upto(run, "static let roleContext", "\n"),
        _upto(run, "static let tiers", "\n    ]"),
        decl(run, "static func stripHashtags("), decl(run, "static func duration("), decl(run, "static func cjkShare("),
        decl(run, "static func tier("), decl(run, "static func prompt(title:"), decl(run, "static func parse(_ raw"),
        decl(run, "static func linkTimes("),
    ])
    return f'''
import Foundation
{rx}
enum YouTube {{ {vid} }}
enum FeedRunner {{
{feed_part}
}}
enum EpisodeRunner {{
{ep_part}
}}
func J(_ v: Any) -> Any {{ v }}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
func cases(_ k: String) -> [[String: Any]] {{ (input[k] as? [[String: Any]]) ?? [] }}

out["stableID"] = (input["ids"] as? [String] ?? []).map {{ Feed.stableID($0) }}
out["sanitize"] = cases("sanitize").map {{ FeedRunner.sanitize($0["name"] as! String, maxLength: $0["max"] as! Int) }}
out["parseSummary"] = (input["summaries"] as? [String] ?? []).map {{ let r = FeedRunner.parseSummary($0); return [r.tldr, r.body] }}
out["prompt"] = cases("prompt").map {{ FeedRunner.prompt(source: $0["source"] as! String, title: $0["title"] as! String, text: $0["text"] as! String) }}
out["plain"] = (input["plain"] as? [String] ?? []).map {{ FeedRunner.plain($0) }}
out["dayBefore"] = (input["days"] as? [String] ?? []).map {{ FeedRunner.dayBefore($0) }}
out["render"] = cases("render").map {{ c -> String in
    var e = Feed.Entry(); e.title = c["title"] as! String; e.url = c["url"] as! String; e.date = c["date"] as! String; e.at = c["at"] as! String
    return FeedRunner.render(e, source: c["source"] as! String, tldr: c["tldr"] as! String, body: c["body"] as! String,
                             paragraphs: c["paragraphs"] as! [String], captured: Date(timeIntervalSince1970: c["captured"] as! Double)) }}
out["feed"] = (input["feeds"] as? [String] ?? []).map {{ s in Feed.parse(s.data(using: .utf8)!).map {{ [$0.id, $0.title, $0.url, $0.date, $0.at] }} }}

out["hashtags"] = (input["titles"] as? [String] ?? []).map {{ EpisodeRunner.stripHashtags($0) }}
out["duration"] = (input["secs"] as? [Int] ?? []).map {{ EpisodeRunner.duration($0) }}
out["cjk"] = (input["texts"] as? [String] ?? []).map {{ EpisodeRunner.cjkShare($0) }}
out["tier"] = cases("tier").map {{ EpisodeRunner.tier(duration: $0["sec"] as! Int, text: $0["text"] as! String, length: $0["length"] as! String) }}
out["epPrompt"] = cases("epPrompt").map {{ c -> String in
    let paras = (c["paras"] as! [[Any]]).map {{ (($0[0] as! NSNumber).doubleValue, $0[1] as! String) }}
    return EpisodeRunner.prompt(title: c["title"] as! String, duration: c["sec"] as! Int, paragraphs: paras, length: c["length"] as! String) }}
out["epParse"] = (input["epRaws"] as? [String] ?? []).map {{ let s = EpisodeRunner.parse($0); return ["tldr": s.tldr, "body": s.body, "guests": s.guests, "topics": s.topics] as [String: Any] }}
out["link"] = cases("link").map {{ EpisodeRunner.linkTimes($0["text"] as! String, url: $0["url"] as! String) }}
out["roleContext"] = EpisodeRunner.roleContext
out["lengthInstruction"] = FeedRunner.lengthInstruction
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


# ---------------------------------------------------------------- 输入

LONG_ZH = "这是一段中文内容。" * 30
DAYS = ["20261119", "20260101", "20240301", "20261301", "", "abc", "20260229"]
IDS = ["https://e.com/a", "", "https://e.com/中文?q=1&x=é", "guid-with-emoji-🎙️", "tag:blog,2026:/p/1"]

SANITIZE = [(n, m) for n in [
    'a/b:c*d?e"f<g>h|i', "", "   ", "...", " .. 名字 ", ".hidden", "中" * 150, "ab " * 60, "a  \t\n b", "x" * 99 + " y",
    "名字　全角空格", "Café", "Café au lait", "a" * 79 + " " + "b" * 5, "../../etc/passwd",
] for m in (100, 80)]

SUMMARIES = [
    "TLDR: 一句话\n- 要点一\n- 要点二",
    "tldr: 小写前缀\n正文",
    "  TLDR：全角冒号不算\n- 要点",
    "- 没有 TLDR 的第一行\n- 第二行",
    "\n\n  - 前面有空行\n正文",
    "TLDR: 只有一行",
    "",
    "   \n  ",
    "TLDR: a\nTLDR: b\n正文",
    "TLDR:\n- 空的 TLDR\n- 要点",
    "说明 TLDR: 中间\n- x",
    "x" * 100,
    "- " + "长" * 80 + "\n- b",
    "TLDR: 带: 多个: 冒号\n- 要点",
]

# 手机和电脑对不上的输入（已知差异，见各测试上的 xfail 说明）
SANITIZE_XF = [("👨‍👩‍👧‍👦 family " * 12, 100), ("🎙️" * 120, 80), ("e\u0301" * 120, 100)]
SUMMARY_XF = ["- 尾巴带横线 -\n- 第二行"]

PROMPTS = [
    {"source": "硅谷101", "title": "标题 {brace} 与 {0}", "text": "正文一\n正文二"},
    {"source": "", "title": "", "text": ""},
    {"source": "S", "title": "T", "text": "x" * 120005},
    {"source": "Blog", "title": "Mixed 中英 \"quotes\" & <tags>", "text": '"""三引号"""\n\\反斜杠 $dollar \\(x)'},
]

PLAIN = ["", "第一段\n\n第二段", "![图](a.png)\n\n正文\n\n\n\n![](b.png) 后面", "  \n\n  \n\nonly\n\n", "a ![x](y) b\n\nc"]

RENDER_BASE = dict(title="标题", url="https://e.com/a", date="20261119", at="2026-11-19T21:12:00+08:00", source="来源",
                   tldr="一句话", body="- 要点", paragraphs=["段一", "段二"], captured=1795000000.0)
RENDER_VARIANTS = [{}, {"at": ""}, {"date": "", "at": ""}, {"url": ""}, {"tldr": ""}, {"body": ""}, {"paragraphs": []},
                   {"at": "2026-11-19T13:12:00Z", "date": "20261119"}, {"at": "2026-11-19T23:30:00-05:00", "date": "20261120"},
                   {"title": "中英 mixed | pipe # hash", "source": "a|b"}, {"captured": 1795000000.9},
                   {"date": "20261119", "at": "2026-11-20T01:00:00+08:00"}, {"paragraphs": ["末尾有换行\n", " 前导空格"]},
                   {"date": "1999"}, {"captured": 1766000000.0}]

RSS = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<title>示例</title>
<item><title>第一篇 &amp; 特殊</title><link>https://e.com/1</link><guid>g-1</guid><pubDate>Thu, 19 Nov 2026 13:12:00 GMT</pubDate>
<description>摘要</description></item>
<item><title></title><link>https://e.com/2</link><guid>g-2</guid><pubDate>Fri, 20 Nov 2026 00:00:00 GMT</pubDate></item>
<item><link>https://e.com/3</link><pubDate>Sat, 21 Nov 2026 21:12:00 +0800</pubDate></item>
<item><title>没有链接有 guid</title><guid>https://e.com/4</guid></item>
<item><title>什么 id 都没有</title></item>
<item><title><![CDATA[CDATA 标题 <b>x</b>]]></title><link>https://e.com/6</link><guid>g-6</guid><pubDate>Sun, 22 Nov 2026 21:12:00</pubDate></item>
<item><title>   带空白   </title><link>https://e.com/7</link><guid>g-7</guid><pubDate>garbage</pubDate></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Atom 示例</title>
<entry><title>A1</title><id>tag:x,2026:1</id><link rel="alternate" href="https://e.com/a1"/><published>2026-11-19T21:12:00+08:00</published></entry>
<entry><title>A2</title><id>tag:x,2026:2</id><link rel="self" href="https://e.com/self"/><link href="https://e.com/a2"/><updated>2026-11-19T00:00:00Z</updated></entry>
<entry><title>A3</title><link href="https://e.com/a3"/><published>2026-11-19</published></entry>
</feed>"""

TITLES = ["Hello #ai #podcast", "Episode #12", "C#", "#onlytag", "#a #b", "中文标题 #播客 #AI", "x  #t1", "标题 #123", "标题 # 空格",
          "", "  ", "Title #tag1#tag2", "标题 #tag　", "A #b c"]
SECS = [0, 1, 59, 60, 61, 3599, 3600, 3601, 86399, 90061, 360000]
TEXTS = ["", "纯中文内容", "pure english", "中英 mixed 混排 text", "12345 !!!", "日本語のテキスト", "한국어 text", "ÀÉ 中", "a" * 10 + "中" * 10]
TIER_CASES = [{"sec": s, "text": t, "length": l} for s in (0, 600, 35 * 60, 35 * 60 + 1, 75 * 60, 75 * 60 + 1, 7200)
              for t in ("", "字" * 3000, "a" * 5000 + "b" * 100000, "a" * 2000) for l in ("short", "medium", "long", "weird")]
PARAS_TS = [[0, "无时间的一段"], [75.5, "有时间的 second"], [3725, "Third 第三段"]]
PARAS_NOTS = [[0, "中文节目没有时间戳"], [0, "第二段"]]
PARAS_EN = [[0, "English only paragraph about GPUs. " * 5], [0, "More text."]]
EP_PROMPTS = [{"title": t, "sec": s, "paras": p, "length": l}
              for t, s, p, l in [("中文节目", 3000, PARAS_TS, "medium"), ("English show", 5000, PARAS_EN, "long"),
                                 ("无时间", 0, PARAS_NOTS, "short"), ("边界 {title}", 7200, PARAS_TS, "medium"),
                                 ("空", 0, [], "medium")]]
EP_RAWS = [
    "TLDR: 一句话\n嘉宾: A, B（主持人，C）、D\n话题: 算力，推理成本\n\n### 本期要点\n- x\n",
    "**TLDR:** 加粗\n- 嘉宾：无\n话题：x、y\n\n正文",
    "没有头部\n- 第一条\n- 第二条",
    "",
    "   ",
    "TLDR: a\nTLDR: b\n正文",
    "嘉宾: Jason (Jason Calacanis，主持人), Alex\n话题: 一，二，\n\n### 要点\n正文",
    "> TLDR：引用块\n\n## 标题\n正文第一行",
    "### 先出标题\nTLDR: 头部之后才出现\n正文",
    "TLDR:\n\n正文只有一行",
    "# 标题\n\n" + "长" * 90,
    "话题: (未闭合，括号, 还有\n正文",
]
LINKS = [
    {"text": "见 [12:34] 和 [1:02:03] 以及 [5:07](https://x.com)", "url": "https://www.youtube.com/watch?v=abcDEF_1234"},
    {"text": "[0:05]", "url": "https://youtu.be/abcDEF_1234?t=30"},
    {"text": "[12:34]", "url": "https://example.com/watch?v=abc"},
    {"text": "[12:34]", "url": ""},
    {"text": "[99:99] [1:2] [123:45]", "url": "https://www.youtube.com/watch?v=abcDEF_1234&list=PL1#frag"},
    {"text": "", "url": "https://www.youtube.com/watch?v=abcDEF_1234"},
    {"text": "[12:34]", "url": "https://m.youtube.com/watch?feature=share&v=abcDEF_1234"},
    {"text": "[12:34]", "url": "https://www.youtube.com/watch?feature=share&v=abcDEF_1234"},
    {"text": "[12:34]", "url": "https://www.youtube.com/watch?v=abc-DEF_12&t=5"},
]


@pytest.fixture(scope="module")
def got():
    probe = build("feedflow", SOURCES, _main())
    payload = {
        "ids": IDS, "sanitize": [{"name": n, "max": m} for n, m in SANITIZE + SANITIZE_XF], "summaries": SUMMARIES + SUMMARY_XF, "prompt": PROMPTS, "plain": PLAIN,
        "days": DAYS,
        "render": [dict(RENDER_BASE, **v) for v in RENDER_VARIANTS], "feeds": [RSS, ATOM],
        "titles": TITLES, "secs": SECS, "texts": TEXTS, "tier": TIER_CASES, "epPrompt": EP_PROMPTS, "epRaws": EP_RAWS, "link": LINKS,
    }
    return probe.run(payload)


# ---------------------------------------------------------------- 订阅：条目 id、文件名、小结、笔记

def test_stable_id_matches(got):
    assert got["stableID"] == [sources._stable_id(s) for s in IDS]


@pytest.mark.parametrize("zone_name", ["Asia/Shanghai", "America/Los_Angeles"])
def test_feed_parse_matches_fetch_rss_playlist(zone, zone_name, monkeypatch):
    """同一份 RSS / Atom：条目 id、标题（空的补 Untitled-N）、链接、发表那天、发表时刻，手机和电脑一样。"""
    zone(zone_name)
    probe = build("feedflow", SOURCES, _main())
    sw = probe.run({"feeds": [RSS, ATOM]}, tz=zone_name)["feed"]
    for raw, swift_rows in zip((RSS, ATOM), sw):
        monkeypatch.setattr(sources, "_http_get", lambda *a, **k: raw.encode("utf-8"))
        py = sources.fetch_rss_playlist("https://e.com/feed.xml")["entries"]
        want = [[e["id"], e["title"], e["url"], e.get("publish_date", ""), e.get("publish_at", "")] for e in py]
        assert swift_rows == want


def test_sanitize_matches_python(got):
    for (name, m), g in zip(SANITIZE, got["sanitize"]):
        assert g == pipeline.sanitize_filename(name, m), (name[:30], m)


@pytest.mark.xfail(strict=True, reason="已知差异：按长度截断时，Swift 数「字符」（一个表情、带组合符的字是 1 个），Python 数码点；"
                                       "文件名里有表情或组合符且超长时，两边截出来的名字不同。哪边对待定：手机和电脑要找同一个文件，应统一")
def test_sanitize_truncation_counts_same_unit(got):
    n = len(SANITIZE)
    for (name, m), g in zip(SANITIZE_XF, got["sanitize"][n:]):
        assert g == pipeline.sanitize_filename(name, m), (name[:10], m)


def test_parse_summary_matches_python(got):
    for raw, (tldr, body) in zip(SUMMARIES, got["parseSummary"]):
        want = pipeline.parse_topic_summary(raw)
        assert [tldr, body] == [want["tldr"], want["body"]], raw


@pytest.mark.xfail(strict=True, reason="已知差异：没有 TLDR 行时取第一行当结论。Python 只去掉开头的「- 」和空格（lstrip），"
                                       "Swift 的 trimmingCharacters 两头都去，第一行以「 -」结尾时多去一个「-」。电脑那份是对的参照")
def test_parse_summary_fallback_tldr_keeps_trailing_dash(got):
    for raw, (tldr, body) in zip(SUMMARY_XF, got["parseSummary"][len(SUMMARIES):]):
        want = pipeline.parse_topic_summary(raw)
        assert [tldr, body] == [want["tldr"], want["body"]], raw


def test_item_prompt_matches_python(got):
    assert got["lengthInstruction"] == pipeline.PER_TOPIC_LENGTH_INSTRUCTIONS["medium"]
    for c, g in zip(PROMPTS, got["prompt"]):
        want = tracking.TRACK_ITEM_PROMPT.format(
            source_name=c["source"], title=c["title"], length_instruction=pipeline.PER_TOPIC_LENGTH_INSTRUCTIONS["medium"],
            text=pipeline._cap_transcript(c["text"], pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS))
        assert g == want, c["title"]


def test_day_before_matches_python(got):
    for d, g in zip(DAYS, got["dayBefore"]):
        if d:   # 空串见下面那条 xfail
            assert g == tracking._day_before(d), d


@pytest.mark.xfail(strict=True, reason="已知差异：空串。Python 原样返回空串，Swift 的宽松 DateFormatter 把空串读成 0001 年再减一天，得到 19991231。"
                                       "手机上 isNewer 先判了 newest.isEmpty，走不到这里；留着是为了以后有人去掉那道判断")
def test_day_before_empty_string(got):
    assert got["dayBefore"][DAYS.index("")] == tracking._day_before("")


def test_render_note_matches_python(got, zone):
    """手机写的订阅笔记（旧写法的小结 / 原文两节）跟 tracking.render_note 一字不差。"""
    zone("Asia/Shanghai")
    for c, g in zip([dict(RENDER_BASE, **v) for v in RENDER_VARIANTS], got["render"]):
        entry = {"title": c["title"], "url": c["url"], "publish_date": c["date"], "publish_at": c["at"],
                 "captured_at": doctime.iso(datetime.fromtimestamp(c["captured"], timezone.utc))}
        want = tracking.render_note(entry, c["source"], {"tldr": c["tldr"], "body": c["body"]}, c["paragraphs"])
        assert g == want, c


# ---------------------------------------------------------------- 单集：小结提示词与解析、时长、链接

def test_episode_duration_matches(got):
    assert got["duration"] == [pipeline.format_duration(s) for s in SECS]


def test_strip_hashtags_matches(got):
    assert got["hashtags"] == [pipeline.strip_title_hashtags(t) for t in TITLES]


def test_cjk_share_matches(got):
    assert got["cjk"] == pytest.approx([pipeline._cjk_share(t) for t in TEXTS])


def test_series_tier_matches(got):
    assert got["tier"] == [pipeline.series_points_tier(c["sec"], c["text"], c["length"]) for c in TIER_CASES]


def test_series_summary_parse_matches(got):
    for raw, g in zip(EP_RAWS, got["epParse"]):
        assert g == pipeline.parse_series_summary(raw), raw


def test_role_context_matches(got):
    assert got["roleContext"] == pipeline.PER_TOPIC_ROLE_CONTEXT["series"]


def _py_series_prompt(c):
    return pipeline.build_series_episode_prompt(
        role_context=pipeline.PER_TOPIC_ROLE_CONTEXT["series"], title=c["title"], duration=c["sec"],
        paragraphs=[(float(t), x) for t, x in c["paras"]], max_chars=pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS, summary_length=c["length"])


@pytest.mark.xfail(strict=True, reason="已知差异：手机的单集提示词比电脑少一行 SUMMARY_VOICE_RULE（不要用「节目指出」这类转述口吻），"
                                       "「观点与分歧」「预测与判断」两节的说明也是旧字。电脑那份是新的（2026-11 改的），手机落后")
def test_series_prompt_matches_python(got):
    for c, g in zip(EP_PROMPTS, got["epPrompt"]):
        assert g == _py_series_prompt(c), c["title"]


def test_series_prompt_matches_python_apart_from_known_wording(got):
    """把上面那三处已知差异按手机的旧字抹平以后，其余的（档位、时间戳、字数上限、中文节目规则、引语规则）两边要一样。"""
    for c, g in zip(EP_PROMPTS, got["epPrompt"]):
        want = _py_series_prompt(c)
        want = want.replace(pipeline.SUMMARY_VOICE_RULE + "\n", "", 1)
        want = want.replace("就写主讲人或嘉宾（写名字）的核心主张", "就写嘉宾的核心主张")
        want = want.replace("<对未来的具体预测或可以日后验证的判断，每条注明是谁说的；没有就省略这一节（连标题一起），不要写\"没有明确预测\">",
                            "<节目里对未来的具体预测或可以日后验证的判断，每条注明是谁说的；没有就省略这一节（连标题一起）>")
        assert g == want, c["title"]


def test_link_timestamps_matches(got):
    for c, g in zip(LINKS, got["link"]):
        assert g == pipeline.linkify_timestamps(c["text"], c["url"]), c
