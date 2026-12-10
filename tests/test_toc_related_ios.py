"""手机目录最后一行「相关推荐」：有推荐才放，点了滚到页尾那一块（规格-摘要目录模型视频四项 第 2 条）。静态检查接线。"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "apps/mobile-ios/Spark"


def src(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_related_section_reports_count_and_has_anchor():
    s = src("RelatedViews.swift")
    assert 'static let anchor = "related-section"' in s
    assert "var onCount: (Int) -> Void" in s
    assert "onCount(rows.count)" in s
    assert ".id(Self.anchor)" in s


def test_reader_wires_related_row_into_toc():
    s = src("ReaderShell.swift")
    assert "RelatedSection(key: key) { relatedCount = $0 }" in s
    assert "hasRelated: relatedCount > 0 && features.related" in s
    assert "onRelated: { jump = Self.jumpRelated }" in s
    # 滚动：特殊值先于一般跳转处理，滚到 anchor
    i = s.index(".onChange(of: jump)")
    body = s[i:i + 700]
    assert "if i == Self.jumpRelated" in body
    assert "proxy.scrollTo(RelatedSection.anchor, anchor: .top)" in body
    assert body.index("Self.jumpRelated") < body.index("isMath")


def test_toc_sheet_row_only_when_has_related():
    s = src("ReaderSheets.swift")
    assert "var hasRelated = false" in s
    assert "if hasRelated, let onRelated" in s
    assert 'Text("相关推荐")' in s
    # 没有小标题但有推荐时，不再显示「没有小标题」
    assert "headings.isEmpty && !hasRelated" in s
    # 「相关推荐」放在小标题之后、划线页签之前
    assert s.index("ForEach(headings") < s.index('Text("相关推荐")') < s.index("inlineMarks == nil")
