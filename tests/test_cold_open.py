"""片头预告（apps/summit/cold_open.py）：开头先放的剪辑，后面正文里会再讲一遍；整理稿放引用块、小结不带它。"""
from apps.summit import cold_open, pipeline

# 预告里的话，正文里会原样再出现
A = "Some of the actors are not ideal and some of the actors are not really people we can trust at all."
B = "It is up to the chip company how to run their own company and that is not our business."
C = "This is part of my theory for why people do not like this technology and it is a holdover."
GREETING = "Thank you for having us here at your headquarters in San Francisco today."


def _body():
    filler = [f"Question number {i} about topic {i} and what the future of the whole industry looks like in detail {i * 7}." for i in range(30)]
    ps = [(160 + i * 20, s) for i, s in enumerate(filler)]
    ps[3] = (ps[3][0], A + " It matters.")
    ps[5] = (ps[5][0], B)
    ps[9] = (ps[9][0], "And " + C)
    return ps


def _episode(with_teaser=True):
    head = [(0, A), (6, B), (13, "[music]"), (20, C), (28, "decades."), (34, GREETING)]
    if not with_teaser:
        head = [(0, GREETING), (10, "Yeah, I do not think anyone knows for sure what happens next, but I would say a few things.")]
    return head + [(40 + i, f"Warm up line {i} nothing repeated here at all {i * 13}.") for i in range(3)] + _body()


def test_预告被认出来_正文第一句不受影响():
    ps = _episode()
    k = cold_open.detect(ps)
    assert k == 5                          # A、B、[music]、C、「decades.」；到问候语为止
    assert ps[k][1] == GREETING


def test_没有预告不误伤():
    assert cold_open.detect(_episode(with_teaser=False)) == 0


def test_只有一段命中或太短不判定():
    ps = [(0, A), (6, "Hello and welcome to the show everybody this is a long greeting line today."), (12, "x")] + _body()
    assert cold_open.detect(ps) == 0
    assert cold_open.detect([(0, A), (5, B)]) == 0       # 没有正文可比
    assert cold_open.detect([]) == 0


def test_中文按字比():
    zh = ["我们现在的判断是人工智能会改变所有行业的工作方式和组织形态", "真正的难点不是模型本身而是怎样把它放进真实的业务流程里"]
    body = [(160 + i * 20, f"第{i}个问题是关于完全不同的话题而且这一段话足够长所以不会重复{i * 11}号") for i in range(20)]
    body[4] = (body[4][0], "回头说 " + zh[0] + " 这一点很重要")
    body[8] = (body[8][0], zh[1] + "，这是核心。")
    ps = [(0, zh[0]), (8, zh[1]), (16, "欢迎来到本期节目，今天我们请到了一位重要的嘉宾来聊聊他的故事")] + body
    assert cold_open.detect(ps) == 2


def test_引用块():
    ps = _episode()
    teaser, body = cold_open.split(ps)
    q = cold_open.quote_block(teaser, ["主持人", "嘉宾", "主持人", "嘉宾", "主持人"])
    assert q.startswith("> **片头预告**")
    assert "> 主持人：" + A in q and "[music]" not in q
    assert cold_open.quote_block([]) == ""
    assert body[0][1] == GREETING


def test_整理稿放预告引用块_不把预告交给模型(monkeypatch):
    seen = {}

    def fake(entry, paragraphs, speakers, speaker_mode, *a, **kw):
        seen["paras"], seen["speakers"] = paragraphs, speakers
        return "整理后的正文", "zh"
    monkeypatch.setattr(pipeline, "_generate_speech_script", fake)
    ps = _episode()
    spk = [f"人{i}" for i in range(len(ps))]
    text, mode = pipeline.generate_speech_script({}, ps, spk, "multi", "en", "zh", "x", "k", "m")
    assert seen["paras"][0][1] == GREETING and seen["speakers"][0] == "人5"
    assert text.startswith("> **片头预告**") and text.endswith("整理后的正文") and mode == "zh"
    seen.clear()      # 没有预告：原样透传
    text, mode = pipeline.generate_speech_script({}, _episode(False), None, None, "en", "zh", "x", "k", "m")
    assert text == "整理后的正文" and len(seen["paras"]) == len(_episode(False))
    # 双语（字典）：每种语言前面都放
    monkeypatch.setattr(pipeline, "_generate_speech_script", lambda *a, **k: ({"zh": "中", "en": "英"}, "separate"))
    text, _ = pipeline.generate_speech_script({}, ps, None, None, "en", "separate", "x", "k", "m")
    assert text["zh"].startswith("> **片头预告**") and text["en"].endswith("英")


def test_小结不带预告(monkeypatch):
    sent = {}

    def fake(prompt, *a, **k):
        sent["prompt"] = prompt
        return "TLDR: x\n- y"
    monkeypatch.setattr(pipeline, "_cached_summarize", fake)

    class Job:
        content_type, role_context, length_instruction, max_transcript_chars = "talk", "", "", 100000
        backend, api_key, model, api_base, llm_cache, stop_flag = "b", "k", "m", "", "", None
    ps = _episode()
    pipeline._summarize_entry(Job(), {"duration": 3000}, "t", ps, "\n".join(t for _, t in ps))
    assert A in sent["prompt"]            # 正文里本来就有一遍
    assert sent["prompt"].count(A) == 1   # 预告那一遍没有带进去
    assert GREETING in sent["prompt"]
