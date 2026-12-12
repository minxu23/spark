"""补取回来的字幕：只收 VTT 或 SRT，解析不过的拒收（v0.6 批 6d）。

上传的内容只当数据：解码成文本、逐行看格式、统一写成 VTT。不执行，不当 HTML 渲染，不收任意文本。
"""

from __future__ import annotations

import re

MAX_BYTES = 2 * 1024 * 1024
MAX_CUES = 20000
_TIME = r"(?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{3}"
_VTT_CUE = re.compile(rf"^({_TIME})\s+-->\s+({_TIME})(?:\s+.*)?$")
_SRT_CUE = re.compile(rf"^({_TIME})\s+-->\s+({_TIME})\s*$")
_LANG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")


class BadSubtitle(ValueError):
    """内容不是合格的字幕。消息给人看。"""


def valid_lang(lang) -> str:
    if not isinstance(lang, str) or not _LANG.fullmatch(lang):
        raise BadSubtitle("字幕语言不对")
    return lang


def to_vtt(data: bytes) -> str:
    """校验并统一成 VTT 文本。VTT 要以 WEBVTT 开头；SRT 要有序号加时间行。至少一条带文字的字幕。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise BadSubtitle("没有收到字幕内容")
    if len(data) > MAX_BYTES:
        raise BadSubtitle("字幕太大（最多 2 MiB）")
    try:
        text = bytes(data).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BadSubtitle("字幕不是 UTF-8 文本") from None
    if "\x00" in text:
        raise BadSubtitle("字幕里有不该出现的字符")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("WEBVTT"):
        return _check(text, _VTT_CUE, "VTT").rstrip("\n") + "\n"
    cues = _srt_to_vtt(text)
    return cues


def _blocks(text: str):
    return [b for b in re.split(r"\n{2,}", text.strip("\n")) if b.strip()]


def _check(text: str, pattern, kind: str) -> str:
    cues = 0
    for block in _blocks(text):
        lines = block.split("\n")
        for i, line in enumerate(lines):
            if pattern.match(line):
                if not any(l.strip() for l in lines[i + 1:]):
                    break                       # 只有时间没有文字：不算
                cues += 1
                break
    if cues == 0:
        raise BadSubtitle(f"不是合格的 {kind} 字幕：没有找到带文字的字幕条")
    if cues > MAX_CUES:
        raise BadSubtitle("字幕条数太多")
    return text


def _srt_to_vtt(text: str) -> str:
    out, cues = ["WEBVTT", ""], 0
    for block in _blocks(text):
        lines = block.split("\n")
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        if not lines or not _SRT_CUE.match(lines[0]):
            raise BadSubtitle("不是合格的 VTT 或 SRT 字幕")
        body = [l for l in lines[1:] if l.strip()]
        if not body:
            continue
        start, end = _SRT_CUE.match(lines[0]).groups()
        out += [f"{start.replace(',', '.')} --> {end.replace(',', '.')}", *body, ""]
        cues += 1
        if cues > MAX_CUES:
            raise BadSubtitle("字幕条数太多")
    if cues == 0:
        raise BadSubtitle("不是合格的 VTT 或 SRT 字幕：没有找到带文字的字幕条")
    return "\n".join(out)
