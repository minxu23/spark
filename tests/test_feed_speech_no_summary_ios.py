"""手机自己写的整理稿预览（FeedRunner.speechText）要跟电脑最后存的那份同一结构：
单集小结只在笔记里，整理稿里没有「## 单集小结」，开头留一行指向笔记的链接（电脑 pipeline._point_files_to_note）。
2026-12-11：手机处理了一期，预览里带着小结，电脑的整理稿没有；手机在流量下不下载整理稿，页签上半截一直是小结。"""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "apps/mobile-ios/Spark/FeedRunner.swift"


def _speech_text_body() -> str:
    s = SRC.read_text(encoding="utf-8")
    i = s.index("var speechText: String?")
    j = s.index("var transcriptText: String", i)
    return s[i:j]


def test_手机写的整理稿不带单集小结():
    body = _speech_text_body()
    assert "## 单集小结" not in body and "summary.tldr" not in body and "summary.body" not in body


def test_手机写的整理稿开头链到笔记_简讯没有():
    body = _speech_text_body()
    assert "- 单集笔记：[打开笔记](<../\\(notePath)>)" in body
    assert re.search(r"if !short \{ lines\.append\(\"- 单集笔记", body)


def test_链接行格式跟电脑一致():
    py = (Path(__file__).resolve().parent.parent / "apps/summit/pipeline.py").read_text(encoding="utf-8")
    assert "f\"- 单集笔记：{_md_link('打开笔记', '../' + note_rel" in py
