"""以前拒绝过的回复不进提示词（小模型会照着上一句再拒一次）。"""
from core import tag_organize as t

LIB = {"counts": {}, "entries": [], "root": "/tmp/none"}


def test_refusal_not_in_prompt():
    hist = [{"role": "user", "text": "重新设计会议图标"},
            {"role": "agent", "text": "这个我做不了。没有这个指令。"},
            {"role": "user", "text": "再试一次"}]
    p = t.build_prompt(hist, [], LIB, "2026-12-12")
    assert "重新设计会议图标" in p and "再试一次" in p
    assert "智能体：这个我做不了" not in p


def test_normal_reply_kept():
    hist = [{"role": "user", "text": "有多少篇"}, {"role": "agent", "text": "共 3 篇。"}]
    assert "智能体：共 3 篇。" in t.build_prompt(hist, [], LIB, "2026-12-12")
