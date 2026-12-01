"""相关推荐：core/related.py 的打分和排序、core/related_store.py 的 Spark/.related.json，阅读器的 /api/related 和文末占位。全部用临时笔记库。"""

import json
import math
import os
import subprocess
import sys
import threading
import urllib.parse

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import related, related_store  # noqa: E402


TEST_TIMEOUT = 30   # 秒。这个文件里最慢的用例不到 2 秒


class _Hang(BaseException):
    """限时到了。不继承 Exception：排程里「开不起来就记一行再试」的 except Exception 会把它吞掉，接着转。"""


@pytest.fixture(autouse=True)
def _no_hang():
    """每个用例限时：排程逻辑改坏了（比如少了「已经有子进程在跑」的判断）会原地转圈，
    没有限时整套测试就卡在这里不结束，而不是报失败。用 SIGALRM，在主线程里打断纯 Python 的死循环和等锁。"""
    import signal
    if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def boom(signum, frame):
        raise _Hang(f"这个用例跑了 {TEST_TIMEOUT} 秒还没结束：多半是排程转圈了")

    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(TEST_TIMEOUT)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _it(path, title="", summary="", tags=(), typ="clip", source="", date=""):
    return {"path": path, "title": title, "summary": summary, "tags": list(tags), "type": typ,
            "source": source, "date": date}


def test_分词_拉丁词_停用词_纯数字():
    assert related.tokens("The GPT-4.5 and C++ for 2026, 30 AI.") == ["gpt-4.5", "c++", "2026", "ai"]
    assert related.tokens("a b the of 7") == []
    assert related.tokens("end-.") == ["end"]      # 结尾的 . 和 - 去掉


def test_分词_汉字二字组():
    assert related.tokens("机器人触觉") == ["机器", "器人", "人触", "触觉"]
    assert related.tokens("我 和 你") == []        # 单字成不了二字组
    assert related.tokens("AI芯片，大模型") == ["ai", "芯片", "大模", "模型"]


def test_特征_权重取最大_标签带井号():
    f = related.features(_it("p", title="Robot 机器人", summary="robot arm " + "x" * 400 + " late", tags=[" Robot "]))
    assert f["#robot"] == 3.0
    assert f["robot"] == 2.0            # 标题 2、摘要 1，取 2
    assert f["arm"] == 1.0 and "late" not in f   # 摘要只取前 300 字符



def test_来源名拆成词():
    assert related.source_tokens("nber.org") == ["nber"]
    assert related.source_tokens("www.youtube.com/videos") == ["youtube"]
    assert related.source_tokens("The Latent-Space Podcast") == ["latent", "space", "podcast"]
    assert related.source_tokens("a16z") == ["a16z"] and related.source_tokens("新智元") == ["新智元"]
    assert related.source_tokens("x.pdf / ai") == []
    f = related.features(_it("p", title="nber", source="NBER.org"))
    assert f["nber"] == 2.0     # 标题和来源都是 2，取大的；没有前缀，和标题词是同一个键


def test_正文空间_词频取对数_并进元信息的非标签词():
    it = _it("p", title="robot", summary="arm", tags=["Robot"])
    it["body"] = "gripper gripper gripper robot " + "tail " * 10 + "x" * related.BODY_CHARS + " late"
    meta = related.features(it)
    f = related.body_features(it, meta)
    assert f["gripper"] == pytest.approx(1 + math.log(3))
    assert f["tail"] == pytest.approx(1 + math.log(10))
    assert f["robot"] == 2.0 and f["arm"] == 2.0      # 元信息里的词：max(正文 1 + ln 1, 2.0)
    assert "#robot" not in f and "late" not in f      # 标签不进正文空间；正文只取前 BODY_CHARS 字符


def test_太常见的词丢掉_自己不进结果():
    items = [_it(f"c/{i}.md", title=f"common unique{i}x") for i in range(8)]
    c = related.build(items)           # N=8，阈值 max(5, 1.6)=5；common 出现 8 次，丢
    assert "common" not in c.meta.idf and "common" not in c.body.idf
    assert related.rank(c, "c/0.md") == []
    assert related.rank(c, "不存在.md") == []


def test_分数和排序_同分按日期再按路径():
    items = [_it("t.md", tags=["alpha"]),
             _it("b.md", tags=["alpha"], date="2026-01-01"),
             _it("a.md", tags=["alpha"], date="2026-01-01"),
             _it("z.md", tags=["alpha"], date="2026-02-01")]
    got = [r["path"] for r in related.rank(related.build(items), "t.md")]
    assert got == ["z.md", "a.md", "b.md"]


def test_最终分_元信息加两倍正文_最低分():
    items = [_it("t.md", title="alpha beta gamma delta", summary="s"),
             _it("n.md", title="alpha", tags=["q"])]
    c = related.build(items)
    got = related.rank(c, "t.md", min_score=0.0)
    meta = c.meta.cosines(0)[1]
    body = c.body.cosines(0)[1]
    assert [r["path"] for r in got] == ["n.md"]
    assert got[0]["score"] == round(meta + related.W_BODY_SCORE * body, related.SCORE_DIGITS)
    assert related.rank(c, "t.md", min_score=got[0]["score"] + 0.001) == []
    assert related.MIN_SCORE == 0.15


def test_三种上限():
    items = [_it("t.md", tags=["k"])]
    items += [_it(f"clip{i}.md", tags=["k"], typ="clip", source=f"s{i}", date=f"2026-01-{i + 1:02d}") for i in range(7)]
    items += [_it(f"ep{i}.md", tags=["k"], typ="episode", source="same", date=f"2026-02-{i + 1:02d}") for i in range(5)]
    items += [_it(f"pp{i}.md", tags=["k"], typ="paper", source=f"p{i}", date=f"2026-03-{i + 1:02d}") for i in range(5)]
    items += [_it(f"fill{i}.md", title=f"filler{i}x") for i in range(90)]   # 库大一点，k 才不算太常见（df 18 ≤ 0.2×108）
    c = related.build(items)
    got = related.rank(c, "t.md", total=100)
    groups = [r["group"] for r in got]
    assert groups.count("剪藏") == 5 and groups.count("论文") == 5   # 每组 5
    assert groups.count("节目") == 3                                   # 同一来源 3
    assert len(related.rank(c, "t.md", total=4)) == 4
    assert len(related.rank(c, "t.md")) == 10                          # 默认总数 10
    assert {r["group"] for r in got} == {"剪藏", "论文", "节目"}
    talk = related.rank(related.build([_it("t.md", tags=["k"]), _it("x.md", tags=["k"], typ="talk"),
                                       _it("y.md", tags=["k"], typ="track")]), "t.md")
    assert {r["path"]: r["group"] for r in talk} == {"x.md": "节目", "y.md": "信息"}


def test_理由_标签先于词_不列汉字_最多三个_用候选的写法():
    items = [_it("t.md", title="robot arm 机器人", tags=["OpenAI", "robot"]),
             _it("o.md", title="robot arm 机器人", tags=["openai ", "Robot"])]
    r = related.rank(related.build(items), "t.md", min_score=0)[0]
    assert r["reason"].startswith("共同：openai、Robot")
    assert r["reason"].count("、") == 2
    only = related.rank(related.build([_it("t.md", title="机器人 arm"), _it("o.md", title="机器人 arm")]), "t.md", min_score=0)[0]
    assert only["reason"] == "共同：arm"            # 汉字二字组不列
    cjk = related.rank(related.build([_it("t.md", title="机器人"), _it("o.md", title="机器人")]), "t.md", min_score=0)[0]
    assert cjk["reason"] == ""
    none = related.rank(related.build([_it("t.md", tags=["x"]), _it("o.md", tags=["x"])]), "t.md", min_score=0)[0]
    assert none["reason"] == "共同：x"


def test_理由_拉丁词按贡献排_两个空间取大的():
    t = _it("t.md", title="zeta")
    t["body"] = "alpha alpha alpha alpha alpha alpha alpha alpha beta"
    o = dict(t, path="o.md")
    c = related.build([t, o])
    r = related.rank(c, "t.md", min_score=0)[0]
    # alpha 正文里 8 次（1 + ln 8 ≈ 3.08）> zeta（标题词在正文空间里 2.0）> beta（1.0）
    assert r["reason"] == "共同：alpha、zeta、beta"


def _filler(n):
    """不相干的填充条目，让 df 阈值像个真实的库。"""
    out = []
    for i in range(n):
        it = _it(f"填充/{i}.md", title=f"filler{i}q 第{i}篇", tags=[f"杂{i}"], source=f"src{i}")
        it["body"] = f"common words here lorem{i} ipsum{i} dolor{i} 今天天气 第{i}段"
        out.append(it)
    return out


def test_跨语言_只靠正文接上():
    """中文剪藏讲一篇英文论文：标签、标题、摘要、来源一个词都不共有，正文里的英文术语把它们接上。"""
    clip = _it("剪藏/最低工资.md", "最低工资上涨会不会减少就业", "一篇新研究重新估计了最低工资的就业效应。", ["劳动经济"],
               "clip", "某公众号", "2026-10-01")
    clip["body"] = ("这篇 NBER working paper 用 bunching estimator 重新估计 minimum wage 的 employment elasticity，"
                    "数据来自 QCEW，结论是 disemployment effects 很小。作者沿用了 Cengiz Dube Lindner Zipperer 的方法。")
    paper = _it("论文/bunching.md", "The Effect of Minimum Wages on Low-Wage Jobs", "We estimate the effect on jobs.",
                ["labor"], "paper", "QJE", "2019-05-01")
    paper["body"] = ("Cengiz, Dube, Lindner and Zipperer use a bunching estimator on QCEW data. The employment elasticity "
                     "of the minimum wage is small; disemployment effects are negligible. NBER working paper version.")
    items = [clip, paper] + _filler(20)
    assert not set(related.features(clip)) & set(related.features(paper))   # 元信息空间里没有共同的词
    got = related.rank(related.build(items), clip["path"])
    assert [r["path"] for r in got] == [paper["path"]]
    words = got[0]["reason"][len("共同："):].split("、")
    assert len(words) == 3 and all(w.isascii() for w in words)
    no_body = [dict(it, body="") for it in items]
    assert related.rank(related.build(no_body), clip["path"], min_score=0.0) == []


def test_来源名的词_接上标题写着来源的剪藏():
    """标题写着「【NBER】」的剪藏，碰得到来源是 nber.org 的论文；来源换成别的就碰不到。"""
    clip = _it("剪藏/nber.md", "【NBER】最低工资的新证据", "", [], "clip", "某公众号", "2026-10-01")
    paper = _it("论文/mw.md", "Minimum Wages Revisited", "", [], "paper", "nber.org", "2026-09-01")
    got = related.rank(related.build([clip, paper] + _filler(20)), clip["path"])
    assert [r["path"] for r in got] == [paper["path"]] and got[0]["reason"] == "共同：nber"
    other = dict(paper, source="example.org")
    assert related.rank(related.build([clip, other] + _filler(20)), clip["path"], min_score=0.0) == []


def test_全库一次算完_跟逐篇排的一样():
    items = FIXTURE_ITEMS
    got = related.related_map(items)
    c = related.build(items)
    assert set(got) == {it["path"] for it in items}
    for p, recs in got.items():
        assert recs == [{"path": r["path"], "reason": r["reason"], "score": r["score"]} for r in related.rank(c, p)]


# 固定的一小组条目和目标：改了打分要重新看一遍这里的顺序对不对
FIXTURE_ITEMS = [
    _it("剪藏/a1.md", "大模型推理成本为什么一年降了十倍", "推理成本下降来自量化、批处理和新一代芯片。", ["大模型", "推理", "AI芯片"],
        "clip", "新智元", "2026-10-01"),
    _it("剪藏/a2.md", "Inference costs fell 10x in a year", "Quantization, batching and new chips drive inference cost.",
        ["推理", "AI芯片"], "clip", "Latent Space", "2026-10-05"),
    _it("剪藏/a3.md", "英伟达新一代芯片的推理性能", "新芯片的推理吞吐提升，对大模型部署成本有直接影响。", ["AI芯片", "英伟达"],
        "clip", "新智元", "2026-10-09"),
    _it("剪藏/a4.md", "How to cook perfect rice", "A guide to rice, water ratio and timing.", ["烹饪"],
        "clip", "Serious Eats", "2026-09-20"),
    _it("论文/p1.md", "Efficient LLM Inference with Speculative Decoding", "We reduce inference latency of large language models.",
        ["推理", "大模型"], "paper", "arXiv", "2026-08-15"),
    _it("论文/p2.md", "Scaling Laws for Robot Manipulation", "Robot learning benefits from scale in data and model size.",
        ["机器人", "scaling"], "paper", "arXiv", "2026-07-01"),
    _it("信息跟进/a16z/t1.md", "Why robots need foundation models", "Robot foundation models and manipulation data.",
        ["机器人", "大模型"], "track", "a16z", "2026-10-03"),
    _it("信息跟进/a16z/t2.md", "The state of AI chips", "GPU supply, inference demand and chip startups.",
        ["AI芯片"], "track", "a16z", "2026-10-07"),
    _it("播客/notes/e1.md", "第12期 机器人和具身智能", "聊机器人的触觉、数据和大模型。", ["机器人", "大模型"],
        "episode", "硅谷101", "2026-09-30"),
    _it("播客/notes/e2.md", "第13期 推理成本的账", "聊大模型推理成本和芯片。", ["推理", "AI芯片"],
        "episode", "硅谷101", "2026-10-06"),
    _it("演讲/speech/k1.md", "Keynote: Inference at scale", "Serving large models efficiently with new chips.",
        ["推理", "AI芯片"], "talk", "GTC", "2026-03-18"),
    _it("演讲/speech/k2.md", "周末做饭", "米饭和汤的做法。", ["烹饪"], "talk", "家常", "2026-05-01"),
]


FIXTURE_TARGETS = ["剪藏/a1.md", "论文/p2.md", "播客/notes/e2.md", "剪藏/a4.md"]
FIXTURE_EXPECTED = {
    "剪藏/a1.md": ["播客/notes/e2.md", "剪藏/a3.md"],
    "论文/p2.md": ["信息跟进/a16z/t1.md", "论文/p1.md", "演讲/speech/k1.md"],
    "播客/notes/e2.md": ["剪藏/a1.md", "剪藏/a3.md", "播客/notes/e1.md"],
    "剪藏/a4.md": ["演讲/speech/k2.md"],
}


def test_固定条目的排序():
    c = related.build(FIXTURE_ITEMS)
    got = {t: [r["path"] for r in related.rank(c, t)] for t in FIXTURE_TARGETS}
    assert got == FIXTURE_EXPECTED


# ---------------------------------------------------------------- Spark/.related.json（core/related_store.py）

def _clip(folder, name, title, tags, body="", source="新智元"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        f'---\ntitle: "{title}"\nsource: "{source}"\nclipped: 2026-11-0{name[7]}\ntags: {json.dumps(tags, ensure_ascii=False)}\n'
        f'tldr: "{title}"\n---\n\n# {title}\n\n{body}\n', encoding="utf-8")


@pytest.fixture
def lib(tmp_path, monkeypatch):
    """临时笔记库：三篇剪藏，两篇讲机器人触觉、一篇讲芯片。"""
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    clips = tmp_path / "Spark" / "剪藏"
    _clip(clips, "20261101_甲.md", "机器人触觉传感器", ["机器人", "触觉"], "gelsight tactile sensing 触觉")
    _clip(clips, "20261102_乙.md", "机器人手的触觉", ["机器人", "触觉"], "gelsight tactile hand")
    _clip(clips, "20261103_丙.md", "芯片的封装", ["芯片"], "chiplet packaging", source="SemiAnalysis")
    return tmp_path


def test_存储_文件格式(lib):
    data = related_store.build(str(lib))
    assert data["version"] == 1
    assert set(data["docs"]) == {"剪藏/20261101_甲.md", "剪藏/20261102_乙.md"}   # 丙没有推荐，不写
    rec = data["docs"]["剪藏/20261101_甲.md"][0]
    assert set(rec) == {"p", "r"} and rec["p"] == "剪藏/20261102_乙.md" and rec["r"].startswith("共同：")
    text = related_store.dumps(data)
    assert json.loads(text) == data and related_store.parse(text) == data
    lines = text.splitlines()
    assert len(lines) == 4 and lines[1].startswith('"剪藏/20261101_甲.md":[') and text.endswith("\n")
    assert related_store.dumps({"docs": {}}) == '{"docs":{},"version":1}\n'


def test_存储_正文去掉文件头_读不出来当空(lib, monkeypatch):
    seen = {}
    real = related.related_map
    monkeypatch.setattr(related, "related_map", lambda items: seen.update({i["path"]: i["body"] for i in items}) or real(items))
    related_store.build(str(lib))
    body = seen["剪藏/20261101_甲.md"]
    assert "title:" not in body and body.lstrip().startswith("# 机器人触觉传感器") and "gelsight" in body
    assert related_store._body(str(lib), "剪藏/没有.md") == ""


def test_存储_内容没变不写_变了原子写(lib, monkeypatch):
    p = lib / "Spark" / ".related.json"
    assert related_store.refresh(str(lib)) is True
    first = p.read_text(encoding="utf-8")
    writes = []
    real = related_store.atomic.write_text
    monkeypatch.setattr(related_store.atomic, "write_text", lambda path, text: writes.append(path) or real(path, text))
    assert related_store.refresh(str(lib)) is False and writes == []
    _clip(lib / "Spark" / "剪藏", "20261104_丁.md", "芯片封装的新进展", ["芯片"], "chiplet packaging")
    assert related_store.refresh(str(lib)) is True and writes == [str(p)]
    assert p.read_text(encoding="utf-8") != first
    assert not [n for n in os.listdir(lib / "Spark") if n.endswith(".tmp")]
    assert related_store.refresh(str(lib / "没有这个库")) is False   # 没有 Spark/：什么都不做
    assert not (lib / "没有这个库").exists()


def test_存储_读的时候不抛错(lib):
    p = lib / "Spark" / ".related.json"
    assert related_store.load(str(lib)) == {"version": 1, "docs": {}}          # 还没有
    for bad in ("{坏的", "[]", '{"version": 2, "docs": {"a.md": [{"p": "b.md", "r": ""}]}}', '{"version": true, "docs": {}}'):
        p.write_text(bad, encoding="utf-8")
        assert related_store.load(str(lib)) == {"version": 1, "docs": {}}
    p.write_bytes(b"\xff\xfe")
    assert related_store.load(str(lib)) == {"version": 1, "docs": {}}
    p.write_text(json.dumps({"version": 1, "docs": {"a.md": [{"p": "b.md", "r": "共同：x"}, {"p": 3}, "x", {"p": "c.md"}],
                                                    "d.md": "x", "e.md": []}}), encoding="utf-8")
    assert related_store.load(str(lib)) == {"version": 1, "docs": {"a.md": [{"p": "b.md", "r": "共同：x"}, {"p": "c.md", "r": ""}]}}


class FakeTimer:
    def __init__(self, delay, fn):
        self.delay, self.fn, self.cancelled = delay, fn, False

    def cancel(self):
        self.cancelled = True


class Rig:
    """假时钟、假定时器、假子进程：排程逻辑不真等、不真开进程。"""

    def __init__(self, fail_spawn=False):
        self.now = 1000.0
        self.timers: list[FakeTimer] = []
        self.spawned: list[str] = []
        self.watching = []       # [(proc, done)]
        self.fail_spawn = fail_spawn
        self.s = related_store.Scheduler(clock=lambda: self.now, spawn=self.spawn, timer=self.timer,
                                         watch=lambda proc, done: self.watching.append((proc, done)))

    def spawn(self, root):
        if self.fail_spawn:
            raise OSError("开不起来")
        self.spawned.append(root)
        return object()

    def timer(self, delay, fn):
        t = FakeTimer(delay, fn)
        self.timers.append(t)
        return t

    def live(self):
        return [t for t in self.timers if not t.cancelled and t is self.s.timer]

    def advance_and_fire(self):
        """把时钟拨到当前定时器到点的时刻，触发它。"""
        (t,) = self.live()
        self.now += t.delay
        self.s.timer = t   # 定时器触发前 _fire 会先清掉自己
        t.fn()

    def exit(self, rc=0, write_file=None):
        proc, done = self.watching.pop()
        if write_file:
            write_file()
        done(rc)


def _write_related(lib):
    (lib / "Spark" / ".related.json").write_text('{"docs":{},"version":1}\n', encoding="utf-8")


def test_排程_最后一次叫之后等30秒_合并成一次(lib):
    r, root = Rig(), str(lib)
    for _ in range(3):
        r.s.trigger(root)
        r.now += 10
    assert len(r.live()) == 1 and r.live()[0].delay == related_store.DEBOUNCE_SECONDS
    r.now -= 10                                   # 回到最后一次叫的时刻，再按定时器拨
    r.advance_and_fire()
    assert r.spawned == [root] and r.s.timer is None


def test_排程_文件重写了才排同步_没重写和失败都不排(lib):
    root, p, calls = str(lib), lib / "Spark" / ".related.json", []

    def run(rc, write):
        r = Rig()
        r.s.written = lambda: calls.append(rc)
        r.s.trigger(root)
        r.advance_and_fire()
        r.exit(rc, write_file=(lambda: (p.write_text("{}", encoding="utf-8"), os.utime(p, ns=(7, len(calls) + 7)))) if write else None)

    run(0, True)
    assert calls == [0]
    run(0, False)          # 算完内容没变，没写：不排
    run(1, True)           # 失败：不排
    assert calls == [0]


def test_排程_排同步出错不影响下一轮(lib, capsys):
    r, root = Rig(), str(lib)
    r.s.written = lambda: 1 / 0
    r.s.trigger(root)
    r.advance_and_fire()
    r.exit(0, write_file=lambda: _write_related(lib))
    assert "没排上同步" in capsys.readouterr().err and r.s.proc is None


def test_存储_一条都没算出来时不拿空的盖掉有内容的文件(lib, monkeypatch):
    assert related_store.refresh(str(lib)) is True
    p = lib / "Spark" / ".related.json"
    good = p.read_text(encoding="utf-8")
    assert related_store.parse(good)["docs"]
    monkeypatch.setattr(related_store, "build", lambda root: {"version": 1, "docs": {}})
    assert related_store.refresh(str(lib)) is False and p.read_text(encoding="utf-8") == good
    p.write_text('{"docs":{},"version":1}\n', encoding="utf-8")       # 本来就是空的：照常
    assert related_store.refresh(str(lib)) is False


def test_排程_子进程在跑时迟到的定时器不再开一个(lib):
    r, root = Rig(), str(lib)
    r.s.trigger(root)
    old = r.live()[0]
    r.advance_and_fire()
    assert r.spawned == [root]
    r.s.trigger(root)        # 算的途中又叫：等着
    r.now += 10_000          # 时间早就过了间隔
    old.fn()                 # 早先那个定时器晚到（取消得晚）：子进程还在跑，不能再开
    assert r.spawned == [root]


def test_排程_定时器早到_等的途中又叫过_重新定时(lib):
    r, root = Rig(), str(lib)
    r.s.trigger(root)
    t = r.live()[0]
    r.now += 20
    r.s.trigger(root)                             # 又叫：从这一刻起再等 30 秒
    assert t.cancelled and r.live()[0].delay == 30
    r.s.timer = t
    t.fn()                                        # 旧定时器晚到（取消晚了）：没到点，不开
    assert r.spawned == [] and r.live()[0].delay == pytest.approx(30)


def test_排程_同时只开一个_算的途中再叫只排一轮_隔600秒(lib):
    r, root = Rig(), str(lib)
    r.s.trigger(root)
    r.advance_and_fire()
    start = r.now
    for _ in range(5):
        r.s.trigger(root)                         # 子进程在跑：不定时器、不开第二个
    assert r.live() == [] and r.spawned == [root]
    r.now += 50
    _write_related(lib)
    (lib / "Spark" / "剪藏" / "20261109_新.md").write_text("# 新的一篇\n", encoding="utf-8")   # 戳变了
    r.exit(0)
    (t,) = r.live()
    assert r.now + t.delay == start + related_store.MIN_INTERVAL   # 第二次开离第一次至少 600 秒
    r.advance_and_fire()
    assert r.spawned == [root, root] and r.live() == []


def test_排程_服务起来后第一次不受600秒限制_戳没变不开(lib):
    r, root = Rig(), str(lib)
    r.s.trigger(root)
    assert r.live()[0].delay == 30                # 第一次只等 30 秒
    r.advance_and_fire()
    _write_related(lib)
    r.exit(0)
    assert r.live() == []                         # 没人再叫：不排后续
    r.now += 10000
    r.s.trigger(root)
    r.advance_and_fire()
    assert r.spawned == [root]                    # 戳没变、文件在：不开子进程
    os.remove(lib / "Spark" / ".related.json")
    r.s.trigger(root)
    r.advance_and_fire()
    assert r.spawned == [root, root]              # 文件没了：开


def test_排程_子进程失败_记一行_不记戳_不马上重试(lib, capsys):
    r, root = Rig(), str(lib)
    r.s.trigger(root)
    r.advance_and_fire()
    start = r.now
    r.exit(1)
    assert "退出码 1" in capsys.readouterr().err
    assert root not in r.s.stamps and r.live() == []          # 不重试
    r.s.trigger(root)                                          # 下一次叫：照样等到 600 秒
    (t,) = r.live()
    assert r.now + t.delay == start + related_store.MIN_INTERVAL
    r.advance_and_fire()
    assert r.spawned == [root, root]                           # 戳没记：再算
    _write_related(lib)
    r.exit(0)
    assert r.s.stamps[root] == related_store.stamp(root)       # 成功才记戳（开之前取的戳）


def test_排程_戳在开子进程之前取_算的途中改了下次还算(lib):
    r, root = Rig(), str(lib)
    r.s.trigger(root)
    r.advance_and_fire()
    before = related_store.stamp(root)
    (lib / "Spark" / "剪藏" / "20261109_新.md").write_text("# 途中新加\n", encoding="utf-8")
    _write_related(lib)
    r.exit(0)
    assert r.s.stamps[root] == before != related_store.stamp(root)


def test_排程_笔记库不在_开不起来都不开(lib, tmp_path, capsys):
    r = Rig()
    r.s.trigger(str(tmp_path / "没有这个库"))
    r.advance_and_fire()
    assert r.spawned == [] and r.watching == [] and r.s.last_start is None
    bad = Rig(fail_spawn=True)
    bad.s.trigger(str(lib))
    bad.advance_and_fire()
    assert "没开始重算" in capsys.readouterr().err and bad.s.proc is None and bad.live() == []


def test_排程_取戳的途中又叫_不另开_算完排一轮(lib, monkeypatch):
    r, root = Rig(), str(lib)
    real = related_store.stamp
    def stamping(x):
        r.s.trigger(root)          # 取戳不持锁：这时候叫不会卡住，也不另定时器
        assert r.live() == []
        return real(x)
    monkeypatch.setattr(related_store, "stamp", stamping)
    r.s.trigger(root)
    r.advance_and_fire()
    assert r.spawned == [root] and len(r.watching) == 1
    monkeypatch.setattr(related_store, "stamp", real)
    r.exit(0, write_file=lambda: _write_related(lib))
    assert len(r.live()) == 1      # 途中那一次叫：排一轮后续


def test_排程_refresh_async_出错不抛(monkeypatch, capsys):
    monkeypatch.setattr(related_store, "refresh_async", related_store.REAL_REFRESH_ASYNC)
    monkeypatch.setattr(related_store, "_SCHEDULER", None)
    related_store.refresh_async("/x")
    assert "没排上" in capsys.readouterr().err


def test_开子进程_参数和文件描述符(monkeypatch):
    seen = {}
    monkeypatch.setattr(related_store.subprocess, "Popen", lambda cmd, **kw: seen.update(cmd=cmd, **kw) or "proc")
    assert related_store.spawn_child("/vault/root") == "proc"
    assert seen["cmd"][1:] == ["-m", "core.related_store", "--refresh", "/vault/root"]
    assert seen["cmd"][0] == sys.executable
    assert seen["close_fds"] is True and seen["stdin"] is subprocess.DEVNULL
    assert os.path.isfile(os.path.join(seen["cwd"], "core", "related_store.py"))


def test_等子进程退出_收掉它_回调退出码():
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(3)"], stdin=subprocess.DEVNULL, close_fds=True)
    got = []
    done = threading.Event()
    related_store._watch(proc, lambda rc: (got.append(rc), done.set()))
    assert done.wait(10) and got == [3] and proc.returncode == 3   # wait() 收过了：不是僵尸


def test_子进程入口_降优先级_算好写文件(lib, monkeypatch):
    niced = []
    monkeypatch.setattr(related_store.os, "nice", lambda n: niced.append(n))
    assert related_store.main(["--refresh", str(lib)]) == 0
    assert niced == [10]
    data = related_store.load(str(lib))
    assert "剪藏/20261101_甲.md" in data["docs"]
    mtime = os.stat(related_store.path(str(lib))).st_mtime_ns
    assert related_store.main(["--refresh", str(lib)]) == 0
    assert os.stat(related_store.path(str(lib))).st_mtime_ns == mtime   # 没变：不写


def test_子进程入口_参数不对_库不在_出错(lib, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(related_store.os, "nice", lambda n: None)
    assert related_store.main([]) == 2
    assert related_store.main(["--refresh", str(tmp_path / "没有这个库")]) == 2
    assert not (tmp_path / "没有这个库").exists()
    monkeypatch.setattr(related_store, "build", lambda root="": 1 / 0)
    assert related_store.main(["--refresh", str(lib)]) == 1
    assert "重算失败" in capsys.readouterr().err


def test_触发点_写标签_任务收尾_数据线收进文件(lib, monkeypatch):
    from core import cable_sync, github_sync, tags, vault_events
    github_sync.subscribe_vault_events()   # 任务收尾走 vault_events：跟 spark.py 一样登记，手动分发
    vault_events.start(thread=False)
    calls = []
    monkeypatch.setattr(related_store, "refresh_async", lambda *a, **k: calls.append(a))
    tags.update(str(lib), lambda d: d["aliases"].update({"甲": "乙"}))
    assert calls == [(str(lib),)]
    github_sync.after_task()
    assert vault_events.flush() == 1
    assert len(calls) == 2
    monkeypatch.setattr(related_store, "refresh_async", lambda *a, **k: 1 / 0)   # 出错也不影响写标签、任务收尾
    tags.update(str(lib), lambda d: None)
    github_sync.after_task()
    assert vault_events.flush() == 1

    class Book:
        tasks = {"t1": {"task": {"type": "save"}}}
        def waiting(self): return ["t1"]
        def update(self, *a, **k): pass
    def saved(task):
        cable_sync.remote_tasks._wrote("new")   # 收下了手机上新建的一篇（真的写法见 test_vault_events）
        return "存好了"
    # C7b：数据线同步不再直接排重算，收下了什么按 kind 发「笔记库变了」，由 related 订阅方排
    monkeypatch.setattr(cable_sync.remote_tasks, "save_file", saved)
    assert cable_sync._save_now(Book()) == 1 and vault_events.flush() == 1   # 出错也不影响同步
    monkeypatch.setattr(related_store, "refresh_async", lambda *a, **k: calls.append(a))
    assert cable_sync._save_now(Book()) == 1 and vault_events.flush() == 1 and len(calls) == 3


def test_导入时不算():
    """import spark、阅读器（收集测试时就 import 了，那时还没换成空的 refresh_async）不排重算、不起线程。"""
    import threading
    import spark  # noqa: F401
    from apps.reader import server  # noqa: F401
    sched = related_store._SCHEDULER
    assert sched.timer is None and sched.proc is None and sched.pending == [] and sched.last_start is None
    assert not [t for t in threading.enumerate() if t.name.startswith("spark-related-")]


# ---------------------------------------------------------------- 阅读器

import spark  # noqa: E402
from apps.reader import server as reader  # noqa: E402


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    monkeypatch.setattr(reader, "_RELATED", {})
    clips = tmp_path / "Spark" / "剪藏"
    for name, title, tags in (("20261101_甲.md", "机器人触觉传感器", ["机器人", "触觉"]),
                              ("20261102_乙.md", "机器人手的触觉", ["机器人", "触觉"]),
                              ("20261103_丙.md", "芯片的封装", ["芯片"])):
        _clip(clips, name, title, tags, source="SemiAnalysis" if "丙" in name else "新智元")
    show = tmp_path / "Spark" / "Show"
    for d in ("notes", "speech"):
        (show / d).mkdir(parents=True)
    (show / "Show.md").write_text("# Show\n", encoding="utf-8")
    # 小结和整理稿登记成同一期（core/catalog 第 3 条：没登记的是未归档，各算各的）
    (show / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {
        "e1": {"rank": 1, "ok": True, "entry": {"id": "e1", "title": "机器人触觉", "publish_date": "20260110"},
               "note_relative_path": "notes/20260110 机器人触觉.md",
               "speech_relative_path": "speech/20260110_机器人触觉.md"}}}, ensure_ascii=False), encoding="utf-8")
    (show / "notes" / "20260110 机器人触觉.md").write_text("# 机器人触觉\n\n> 机器人触觉的一期\n", encoding="utf-8")
    (show / "speech" / "20260110_机器人触觉.md").write_text("# 机器人触觉\n\n## 演讲稿\n\nHello.\n\n> 你好。\n", encoding="utf-8")
    (tmp_path / "Spark" / ".tags.json").write_text(
        json.dumps({"version": 1, "docs": {"Show/notes/20260110 机器人触觉.md": ["机器人", "触觉"]}}, ensure_ascii=False),
        encoding="utf-8")
    assert related_store.refresh(str(tmp_path))
    return tmp_path


def _get(path):
    from werkzeug.test import Client
    return Client(spark.application).get(urllib.parse.quote(path, safe="/?=&"))


def test_接口_剪藏的相关推荐(vault):
    r = _get("/read/api/related?path=剪藏/20261101_甲.md")
    items = r.get_json()["items"]
    assert sorted(i["title"] for i in items) == ["机器人手的触觉", "机器人触觉"]
    one = next(i for i in items if i["title"] == "机器人手的触觉")
    assert one["group"] == "剪藏" and one["url"] == "/read/f/%E5%89%AA%E8%97%8F/20261102_%E4%B9%99.md"
    assert one["reason"].startswith("共同：") and "触觉" in one["reason"] and one["source"] == "新智元"
    assert set(one) == {"title", "url", "group", "source", "date", "reason"}
    assert _get("/read/api/related?path=剪藏/没有.md").get_json() == {"items": []}
    assert _get("/read/api/related?path=../..").status_code == 400
    assert _get("/read/api/related?path=剪藏/.x").status_code == 400


def test_接口_只读文件_不现算(vault, monkeypatch):
    monkeypatch.setattr(related, "build", lambda items: 1 / 0)
    monkeypatch.setattr(related, "rank", lambda *a, **k: 1 / 0)
    p = vault / "Spark" / ".related.json"
    data = related_store.load(str(vault))
    data["docs"]["剪藏/20261103_丙.md"] = [{"p": "剪藏/20261101_甲.md", "r": "共同：手写"}, {"p": "剪藏/早删了.md", "r": ""}]
    p.write_text(related_store.dumps(data), encoding="utf-8")
    items = _get("/read/api/related?path=剪藏/20261103_丙.md").get_json()["items"]
    assert [(i["title"], i["reason"]) for i in items] == [("机器人触觉传感器", "共同：手写")]   # 不在了的跳过
    os.remove(vault / "Spark" / "剪藏" / "20261101_甲.md")
    assert _get("/read/api/related?path=剪藏/20261103_丙.md").get_json() == {"items": []}   # 元信息缓存着，文件没了也跳过


def test_接口_文件还没有_空列表并排重算(vault, monkeypatch):
    calls = []
    monkeypatch.setattr(related_store, "refresh_async", lambda *a, **k: calls.append(a))
    os.remove(vault / "Spark" / ".related.json")
    assert _get("/read/api/related?path=剪藏/20261101_甲.md").get_json() == {"items": []}
    assert calls == [()]


def test_接口_整理稿归到这一期的小结(vault):
    main = _get("/read/api/related?path=Show/notes/20260110 机器人触觉.md").get_json()["items"]
    other = _get("/read/api/related?path=Show/speech/20260110_机器人触觉.md").get_json()["items"]
    assert main and main == other


def test_页面_条目页有占位_总览页没有(vault):
    page = _get("/read/f/剪藏/20261101_甲.md").get_data(as_text=True)
    assert 'data-related="/read/api/related?path=%E5%89%AA%E8%97%8F' in page and "<h2>相关推荐</h2>" in page
    assert page.index("</article>") < page.index('class="related"')
    assert "/static/related.js" in page
    assert 'class="related"' not in _get("/read/f/Show/Show.md").get_data(as_text=True)
    assert 'class="related"' in _get("/read/f/Show/speech/20260110_机器人触觉.md").get_data(as_text=True)


def test_坏的文件不报错(vault):
    (vault / "Spark" / ".tags.json").write_text("{坏的", encoding="utf-8")
    (vault / "Spark" / ".related.json").write_text("{坏的", encoding="utf-8")
    r = _get("/read/api/related?path=Show/notes/20260110 机器人触觉.md")
    assert r.status_code == 200 and r.get_json() == {"items": []}
    assert _get("/read/api/related?path=剪藏/20261101_甲.md").status_code == 200
