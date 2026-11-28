"""手机阅读页的排版规则：ReadTypography.swift 用 swiftc 单独编出来核对（正文是不是英文、英文行距、标题倍数），
配色表里的次要字色对比度，以及阅读偏好的默认值。"""

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
IOS = os.path.join(ROOT, "apps", "mobile-ios", "Spark")
SRC = os.path.join(IOS, "ReadTypography.swift")

EN = ("Good typography is invisible. The quick brown fox jumps over the lazy dog while the reader keeps scrolling through "
      "a long essay about layout, rhythm, and the small decisions that make a page easy to read for hours. ") * 2
ZH = "好的排版让人感觉不到它的存在。读者可以连续读很久，眼睛不累，因为每一行的长度、行与行之间的空隙都经过了仔细的取舍。" * 3


def swift_string(s):
    return '"""\n' + s.replace("\\", "\\\\").replace('"""', '\\"\\"\\"') + '\n"""'


CASES = {
    "zh": ZH,
    "en": "# Title\n\n" + EN,
    "bilingual": (EN[:300] + "\n> " + ZH[:120] + "\n") * 4,
    "short": "Hello world, this is short.",
    "empty": "",
    "code_only": "```\n" + "int main() { return 0; } " * 40 + "\n```\n",
    "code_then_zh": "```\n" + "int main() { return 0; } " * 40 + "\n```\n" + ZH,
    "frontmatter": "---\ntitle: " + EN + "\n---\n" + ZH,
    "urls": "https://example.com/some/very/long/path/to/page " * 20,
    "inline_code": ("`" + "abcdefghij" * 30 + "` ") + ZH,
    "en_with_url": EN + " see https://example.com/a/b/c and www.example.org/x",
}


@pytest.fixture(scope="module")
def probe(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("typography")
    lines = ["import Foundation", "func f(_ x: Double) -> String { String(format: \"%.4f\", x) }"]
    for k, v in CASES.items():
        lines.append(f'print("body", "{k}", TextLanguage.isLatinBody({swift_string(v)}))')
    lines += [
        'print("para", "en", TextLanguage.isMainlyLatin("The quick brown fox jumps over the lazy dog."))',
        'print("para", "zh", TextLanguage.isMainlyLatin("这是一段中文，里面夹着 a few English words 但是汉字多"))',
        'print("para", "num", TextLanguage.isMainlyLatin("12345 67890"))',
        'print("para", "short", TextLanguage.isMainlyLatin("OK"))',
    ]
    for name in ("small", "standard", "large"):
        lines.append(f'let s_{name} = HeadingScales.{name}')
        lines.append(f'print("scale", "{name}", f(s_{name}.title), f(s_{name}.section), f(s_{name}.sub), f(s_{name}.minor), '
                     f'f(s_{name}.scale(level: 1)), f(s_{name}.scale(level: 2)), f(s_{name}.scale(level: 3)), '
                     f'f(s_{name}.scale(level: 4)), f(s_{name}.scale(level: 6)))')
    # 默认设置：霞鹜文楷 17 号行高 17 × 1.184，标准行距 11.9
    for lh, ls in [(17 * 1.184, 11.9), (17 * 1.184, 8.5), (23 * 1.184, 25.3), (15 * 1.184, 0.0)]:
        lines.append(f'print("latin", {lh!r}, {ls!r}, f(TypeRule.latinLineSpacing(fontLineHeight: {lh!r}, lineSpacing: {ls!r})))')
    main = d / "main.swift"
    main.write_text("\n".join(lines) + "\n", encoding="utf-8")
    exe = d / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), SRC, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    out = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30).stdout.strip().split("\n")
    got = {}
    for ln in out:
        parts = ln.split()
        got[(parts[0], parts[1])] = parts[2:]
    return got, out


@pytest.mark.parametrize("name,want", [
    ("zh", False), ("en", True), ("bilingual", False), ("short", False), ("empty", False), ("code_only", False),
    ("code_then_zh", False), ("frontmatter", False), ("urls", False), ("inline_code", False), ("en_with_url", True),
])
def test_正文是不是英文(probe, name, want):
    got, _ = probe
    assert got[("body", name)] == [str(want).lower()], "阈值同 apps/reader/server.py body_language：拉丁字母 >= 200 且汉字 < 10%"


def test_一段话是不是主要拉丁字母(probe):
    got, _ = probe
    assert got[("para", "en")] == ["true"]
    assert got[("para", "zh")] == ["false"], "汉字占 10% 以上"
    assert got[("para", "num")] == ["false"], "没有字母"
    assert got[("para", "short")] == ["false"], "太短不开连字符"


def test_标题倍数(probe):
    got, _ = probe
    std = list(map(float, got[("scale", "standard")]))
    assert std[:4] == [1.6, 1.35, 1.15, 1.0], "标准档：篇名 1.6、一二级 1.35、三级 1.15、四到六级 1.0"
    assert std[4:6] == [1.35, 1.35] and std[6] == 1.15 and std[7] == 1.0 and std[8] == 1.0
    small = list(map(float, got[("scale", "small")]))
    large = list(map(float, got[("scale", "large")]))
    # 相邻档的比例跟原来（小 1.15/1.08/1.0，标准 1.3/1.2/1.08，大 1.5/1.35/1.18）一样，误差一位小数
    for new, old_std, old_other, other in [(0, 1.3, 1.15, small), (1, 1.2, 1.08, small), (2, 1.08, 1.0, small),
                                           (0, 1.3, 1.5, large), (1, 1.2, 1.35, large), (2, 1.08, 1.18, large)]:
        assert abs(other[new] - std[new] * old_other / old_std) < 0.01
    for row in (small, std, large):
        title, section, sub, minor = row[:4]
        assert title > section > sub > minor >= 1.0
        assert sub >= 1.05, "三级标题任何一档都比正文明显大"


def test_英文行距收到零点八六倍(probe):
    _, out = probe
    rows = [ln.split() for ln in out if ln.startswith("latin ")]
    assert len(rows) == 4
    for _, lh, ls, new in rows[:3]:
        lh, ls, new = float(lh), float(ls), float(new)
        assert abs((lh + new) / (lh + ls) - 0.86) < 0.001, "整行高度（字体行高 + 行距）是设置给的 0.86 倍（网页 1.75 -> 1.5）"
    assert float(rows[3][3]) == 0.0, "行距本来就是 0：不出负数"


# ---------------------------------------------------------------- 配色

def lum(hexv):
    def ch(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (hexv >> 16) & 255, (hexv >> 8) & 255, hexv & 255
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a, b):
    la, lb = sorted((lum(a), lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def palettes():
    text = open(os.path.join(IOS, "Theme.swift"), encoding="utf-8").read()
    out = {}
    for m in re.finditer(r"static let (\w+) = Palette\((.*?)isDark", text, re.S):
        vals = dict((k, int(v, 16)) for k, v in re.findall(r"(\w+): \.hex\(0x([0-9a-fA-F]+)\)", m.group(2)))
        out[m.group(1)] = vals
    return out


def test_六套配色的次要字色_对比度不低于四点五():
    ps = palettes()
    assert set(ps) == {"parchment", "parchmentDark", "white", "sepia", "gray", "night"}
    for name, p in ps.items():
        for bg in ("paper", "paper2", "chip"):
            assert contrast(p["ink2"], p[bg]) >= 4.5, (name, bg, contrast(p["ink2"], p[bg]))


def test_次要字色是约定的值():
    # 跟网页 static/common/read-prefs.css 一致的值（网页那边另有测试）
    ps = palettes()
    assert ps["parchment"]["ink2"] == 0x6a655b
    assert ps["sepia"]["ink2"] == 0x715e4a
    assert ps["gray"]["ink2"] == 0xd6d6d9
    assert ps["parchment"]["accent"] == 0x1e4a8c


def test_阅读偏好的默认值():
    theme = open(os.path.join(IOS, "Theme.swift"), encoding="utf-8").read()
    assert '"read.margin") ?? "") ?? .medium' in theme, "没设置过边距的人默认 20"
    assert '"medium": 20' in theme and '"standard": 24' in theme, "选过「标准」(24) 的人保持 24"
    assert '"read.align") ?? "") ?? .left' in theme, "对齐默认左对齐"
