"""core/feed_migrate.py 和 tools/migrate_feed_articles.py：旧写法的信息文章换成剪藏写法。只在临时目录里跑。"""

import hashlib
import json
import os
import shutil

import pytest

from core import annotations, clip_compose, clips, feed_migrate as fm
from tools import migrate_feed_articles as mf

OLD = """# Bread Rise

- 来源：Example Lab Blog
- 发布时间：2026年11月17日
- 收录时间：2026年11月18日，21:16（UTC+8）
- 原文链接：https://example.com/bread

## 小结

**用旧手机定时拍照就能画出发酵曲线**

- 背景：作者想知道面团发酵多快。
- 结果：室温高三度，时间缩短四分之一。

## 原文

First paragraph about dough.

Second paragraph.
"""


def conv(text, row=None):
    new, notes = fm.convert(text, source_name="Example Lab Blog", row=row)
    return new, notes, [k for k, _ in notes]


def ok(old, new, **kw):
    assert fm.check(old, new, **kw) == []


# ---------------------------------------------------------------- 纯函数

def test_basic_shape():
    new, _notes, kinds = conv(OLD)
    assert new.startswith('---\ntitle: "Bread Rise"\nsource: "Example Lab Blog"\nurl: "https://example.com/bread"\n'
                          'published: 2026-11-17\nclipped: 2026-11-18\nclipped_at: "2026-11-18T21:16:00+08:00"\n'
                          'tldr: "用旧手机定时拍照就能画出发酵曲线"\n---\n\n# Bread Rise\n')
    assert "- 原文链接：" not in new and "tags:" not in new
    assert "- 发布时间：2026年11月17日\n- 收录时间：2026年11月18日，21:16（UTC+8）\n\n## 摘要\n\n用旧手机" in new
    assert new.endswith("Second paragraph.\n\n[阅读原文](https://example.com/bread)\n")
    assert clip_compose.body_of(new) == "First paragraph about dough.\n\nSecond paragraph."
    assert fm.is_new_format(new) and not fm.is_old_format(new)
    assert kinds == []
    ok(OLD, new)


def test_time_keeps_own_offset_whatever_machine_zone(monkeypatch):
    """时刻照文件里写着的时差写，不换算到这台电脑的时区。"""
    import time
    old_tz = os.environ.get("TZ")
    try:
        for tz in ("Europe/London", "Asia/Shanghai", "America/Los_Angeles"):
            os.environ["TZ"] = tz
            time.tzset()
            new, _n, _k = conv(OLD.replace("2026年11月17日\n", "2026年11月17日，23:30（UTC-5）\n"))
            assert "published: 2026-11-17\npublished_at: \"2026-11-17T23:30:00-05:00\"\n" in new
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_star_front_matter_kept_last():
    old = "---\nstarred: true\nlater: 2026-11-21T09:02:11+00:00\n---\n\n" + OLD
    new, _n, _k = conv(old)
    head = new.split("\n---\n", 1)[0]
    assert head.endswith('tldr: "用旧手机定时拍照就能画出发酵曲线"\nstarred: true\nlater: 2026-11-21T09:02:11+00:00')
    assert annotations.is_starred(new) and annotations.later_value(new) == "2026-11-21T09:02:11+00:00"
    assert new.count("\n---\n") == 1 and "---\n\n# Bread Rise" in new
    ok(old, new)


def test_front_matter_with_own_keys_skipped():
    old = "---\ntitle: x\n---\n\n" + OLD
    new, notes, kinds = conv(old)
    assert new == old and kinds == [fm.SHAPE] and "title" in notes[0][1]


def test_highlight_in_summary_kept_in_reading_note():
    """小结里的划线转换后在「## 摘要」里，读书笔记照样有这一条（批注也在）。"""
    old = OLD.replace("- 背景：作者想知道面团发酵多快。", "- 背景：作者想知道==面团发酵多快==[^note-1]。") \
        + "\n[^note-1]: 好问题\n"
    new, _notes, _kinds = conv(old)
    assert "==面团发酵多快==[^note-1]" in new
    assert fm.lost_reading_notes(old, new) == 0
    items = annotations.reading_note(new)["items"]
    assert [(i["mark"], i["notes"]) for i in items] == [("面团发酵多快", ["好问题"])]
    ok(old, new)
    assert new.endswith("[阅读原文](https://example.com/bread)\n\n[^note-1]: 好问题\n")


def test_check_catches_lost_reading_note_item():
    """读书笔记里少了一条（比如划线挪进了不算的地方）就核对不过。"""
    old = OLD.replace("Second paragraph.", "Second ==paragraph==.")
    new, _n, _k = conv(old)
    broken = new.replace("Second ==paragraph==.", "Second paragraph.").replace(
        "# Bread Rise\n", "# Bread Rise\n\n<!-- ==paragraph== -->\n", 1)
    assert any("读书笔记少了 1 条划线" in b for b in fm.check(old, broken))


def test_indented_first_line_kept_byte_for_byte():
    """正文第一行的缩进（代码块、全角空格）一字不动；check 不去空白比。"""
    for body in ("    code line\n    more code\n\nAfter.", "\u3000\u3000全角缩进的第一段。\n\n第二段。"):
        old = OLD.replace("First paragraph about dough.\n\nSecond paragraph.", body)
        new, _n, _k = conv(old)
        assert "\n## 正文\n\n" + body + "\n\n[阅读原文]" in new
        ok(old, new)
        stripped = new.replace("\n## 正文\n\n" + body, "\n## 正文\n\n" + body.lstrip())
        assert any("逐字" in b for b in fm.check(old, stripped))


def test_front_matter_lines_kept_verbatim():
    old = "---\nstarred: true\nnote: |\n  第一行\n\n  第二行\n---\n\n" + OLD
    new, _n, _k = conv(old)
    assert "tldr: \"用旧手机定时拍照就能画出发酵曲线\"\nstarred: true\nnote: |\n  第一行\n\n  第二行\n---\n" in new
    ok(old, new)
    dropped = new.replace("  第一行\n\n  第二行", "  第一行\n  第二行")
    assert any("文件头" in b for b in fm.check(old, dropped))


def test_literal_reflection_heading_in_body_not_converted():
    """原文里也有一行「## 读后感」：分不清哪段是自己写的，不改，单列。"""
    old = OLD.replace("Second paragraph.", "## 读后感\n\nAuthor's own afterword.") + "\n## 读后感\n\n我的读后感。\n"
    new, notes, kinds = conv(old)
    assert new == old and kinds == [fm.AMBIGUOUS] and "读后感" in notes[0][1]
    odd = OLD + "\n## 读后感\n\n我的。\n\n## Appendix\n\nmore\n"
    assert conv(odd)[2] == [fm.AMBIGUOUS]
    twice = OLD + "\n## 以前的划线\n\n- a\n\n## 以前的划线\n\n- b\n"
    assert conv(twice)[2] == [fm.AMBIGUOUS]


def test_whole_tldr_line_highlighted_with_note():
    old = OLD.replace("**用旧手机定时拍照就能画出发酵曲线**", "**==用旧手机定时拍照==[^note-2]就能画出发酵曲线**") \
        + "\n[^note-2]: 便宜\n"
    new, _n, _k = conv(old)
    assert "\n## 摘要\n\n==用旧手机定时拍照==[^note-2]就能画出发酵曲线\n" in new
    assert 'tldr: "用旧手机定时拍照就能画出发酵曲线"' in new
    ok(old, new)
    # 连星号一起划的：那行不动，一句话照样取
    old2 = OLD.replace("**用旧手机定时拍照就能画出发酵曲线**", "==**用旧手机定时拍照就能画出发酵曲线**==[^note-3]") \
        + "\n[^note-3]: 批注\n"
    new2, _n, _k = conv(old2)
    assert "\n## 摘要\n\n==**用旧手机定时拍照就能画出发酵曲线**==[^note-3]\n" in new2
    assert 'tldr: "用旧手机定时拍照就能画出发酵曲线"' in new2
    ok(old2, new2)


def test_no_bold_first_line_no_tldr():
    old = OLD.replace("**用旧手机定时拍照就能画出发酵曲线**\n\n", "")
    new, _n, kinds = conv(old)
    assert "tldr:" not in new and fm.NO_TLDR in kinds
    ok(old, new)


def test_bilingual_pairs_kept():
    body = ("A long English paragraph about dough rising in a warm kitchen, measured with a camera.\n\n"
            "> 一段关于面团在温暖厨房里发酵、用相机测量的英文段落的译文。\n\n"
            "Another paragraph that is long enough to be translated by the pipeline step.\n\n"
            "> 另一段足够长、会被翻译的段落。")
    old = OLD.replace("First paragraph about dough.\n\nSecond paragraph.", body)
    new, _n, _k = conv(old)
    assert clip_compose.body_of(new) == body
    ok(old, new)


def test_carried_reflection_and_defs_after_link():
    old = OLD.replace("Second paragraph.", "Second ==paragraph==[^note-1].") + (
        "\n## 以前的划线\n\n- ==old mark==[^note-2]\n\n## 读后感\n\n很有意思。\n\n"
        "[^note-1]: 第一条\n[^note-2]: 第二条\n")
    new, _n, _k = conv(old)
    assert ("Second ==paragraph==[^note-1].\n\n[阅读原文](https://example.com/bread)\n\n## 以前的划线\n\n- ==old mark==[^note-2]"
            "\n\n## 读后感\n\n很有意思。\n\n[^note-1]: 第一条\n[^note-2]: 第二条\n") in new
    assert clip_compose.body_of(new) == "First paragraph about dough.\n\nSecond ==paragraph==[^note-1]."
    assert annotations.reflection(new) == "很有意思。"
    assert annotations.note_defs(new) == {1: "第一条", 2: "第二条"}
    ok(old, new)


def test_reflection_only_and_defs_only():
    for tail in ("\n## 读后感\n\n只有读后感。\n", "\n[^note-1]: 孤零零的批注\n"):
        old = OLD + tail
        new, _n, _k = conv(old)
        assert clip_compose.body_of(new) == "First paragraph about dough.\n\nSecond paragraph."
        ok(old, new)


def test_no_link_without_tail_converts():
    old = OLD.replace("- 原文链接：https://example.com/bread\n", "")
    new, _n, kinds = conv(old)
    assert fm.NO_LINK in kinds
    assert 'url: ""' in new and "[阅读原文]" not in new
    assert new.endswith("Second paragraph.\n")
    assert clip_compose.body_of(new) == "First paragraph about dough.\n\nSecond paragraph."
    ok(old, new)


def test_no_link_with_tail_fails_check_with_hazard():
    """没有「[阅读原文]」时 body_of 会把读后感算进正文：核对不过（不改 body_of）。"""
    old = OLD.replace("- 原文链接：https://example.com/bread\n", "") + "\n## 读后感\n\n想法。\n"
    new, _n, kinds = conv(old)
    assert fm.NO_LINK in kinds
    bad = fm.check(old, new)
    assert len(bad) == 1 and "body_of" in bad[0] and "读后感" in bad[0]


def test_link_line_with_notes_kept():
    old = OLD.replace("- 原文链接：https://example.com/bread", "- 原文链接：==https://example.com/bread==")
    new, notes, kinds = conv(old)
    assert fm.LINK_WITH_NOTES in kinds
    assert "- 原文链接：==https://example.com/bread==\n" in new
    assert 'url: "https://example.com/bread"' in new and "[阅读原文](https://example.com/bread)" in new
    # 那行在「## 摘要」前面：读书笔记里不再算，核对不过（不改）
    assert fm.check(old, new) == ["读书笔记少了 1 条划线"]


def test_crlf_bom_and_odd_shapes_unchanged():
    for text, why in ((OLD.replace("\n", "\r\n"), "CRLF"), ("﻿" + OLD, "BOM"),
                      ("前言\n\n" + OLD, "# 标题"), (OLD.replace("## 原文", "## 正文原文"), "两节")):
        new, notes, kinds = conv(text)
        assert new == text and kinds == [fm.SHAPE] and why in notes[0][1]


def test_already_new_format_unchanged():
    new, _n, _k = conv(OLD)
    again, notes, kinds = conv(new)
    assert again == new and kinds == [fm.NEW_ALREADY]
    clip = "---\ntitle: \"x\"\n---\n\n# x\n\n## 摘要\n\na\n\n## 正文\n\nb\n\n[阅读原文](https://x)\n"
    assert conv(clip)[0] == clip


def test_literal_zhengwen_line_inside_original():
    """原文里引用的一行「## 正文」：还是旧写法，整段都算正文；再转一次不变。"""
    body = "First paragraph about dough.\n\n## 正文\n\nQuoted heading above."
    old = OLD.replace("First paragraph about dough.\n\nSecond paragraph.", body)
    assert fm.is_old_format(old) and not fm.is_new_format(old)
    new, _n, kinds = conv(old)
    assert new != old and fm.ODD_HEADINGS in kinds
    assert clip_compose.body_of(new) == body
    assert conv(new)[0] == new
    ok(old, new)
    # 带文件头（星标）的也一样
    old2 = "---\nstarred: true\n---\n\n" + old
    new2, _n, _k = conv(old2)
    assert new2 != old2 and clip_compose.body_of(new2) == body
    ok(old2, new2)


def test_time_lines_unparseable_use_row_or_omit():
    old = OLD.replace("2026年11月17日\n", "不知道\n").replace("2026年11月18日，21:16（UTC+8）", "某天")
    new, notes, kinds = conv(old)
    assert fm.TIME_UNREAD in kinds
    assert "published" not in new.split("\n---\n")[0] and "clipped" not in new.split("\n---\n")[0]
    assert "- 发布时间：不知道\n- 收录时间：某天\n" in new   # 原样留着
    ok(old, new)
    row = {"entry": {"publish_date": "20261117", "captured_at": "2026-11-18T21:16:00+08:00"}}
    new2, _n, _k = conv(old, row)
    assert 'published: 2026-11-17\nclipped: 2026-11-18\nclipped_at: "2026-11-18T21:16:00+08:00"\n' in new2
    guessed = {"entry": {"publish_date": "20261117", "publish_guessed": True}}
    assert "published:" not in conv(old, guessed)[0]


def test_old_time_labels_and_body_url_kept():
    old = OLD.replace("- 发布时间：2026年11月17日", "- 发布日期：2026-11-17") \
        .replace("- 原文链接：https://example.com/bread", "- 原文链接：https://example.com/bread\n- 正文取自：https://example.com/b2")
    new, _n, _k = conv(old)
    assert "published: 2026-11-17\n" in new and "- 发布日期：2026-11-17\n" in new
    assert "- 正文取自：https://example.com/b2\n" in new
    ok(old, new)


def test_check_catches_damage():
    new, _n, _k = conv(OLD)
    assert fm.check(OLD, new.replace("Second paragraph.", "Second para."))
    assert fm.check(OLD, new.replace("- 背景：", "- 背景 "))
    assert fm.check(OLD, new.replace("- 来源：Example Lab Blog\n", ""))


def test_tidy_lines():
    old = OLD.replace("Second paragraph.", "① ==短标题==\n\n01.\n\n② 这是句子。")
    new, _n, _k = conv(old)
    assert fm.tidy_lines(new) == [("① ==短标题==", True), ("01.", False)]


# ---------------------------------------------------------------- 驱动脚本

@pytest.fixture(autouse=True)
def no_server(monkeypatch):
    """测试里别真去看 8760 端口（开发机上 Spark 服务可能开着）。"""
    monkeypatch.setattr(mf, "server_running", lambda port=mf.SERVER_PORT: False)


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "v"
    src = root / "Spark" / "信息跟进" / "Example Lab Blog"
    src.mkdir(parents=True)
    (src / "20261117_Bread.md").write_text(OLD, encoding="utf-8")
    (src / "20261118_Starred.md").write_text("---\nstarred: true\n---\n\n" + OLD.replace("Bread Rise", "Starred"),
                                              encoding="utf-8")
    (src / "20261119_CRLF.md").write_text(OLD.replace("\n", "\r\n"), encoding="utf-8")
    (src / "20261120_NoLink.md").write_text(
        OLD.replace("- 原文链接：https://example.com/bread\n", "") + "\n## 读后感\n\n想法。\n", encoding="utf-8")
    (src / "20261121_Tidy.md").write_text(OLD.replace("Second paragraph.", "① ==短标题=="), encoding="utf-8")
    (src / "Example Lab Blog.md").write_text("# 总览\n\n## 小结\n\nx\n\n## 原文\n\ny\n", encoding="utf-8")
    (src / ".hidden.md").write_text(OLD, encoding="utf-8")
    (src / ".manifest.json").write_text(json.dumps({"entries": {"a": {
        "ok": True, "entry": {"id": "a", "publish_date": "20261117"}, "relative_path": "20261117_Bread.md"}}}),
        encoding="utf-8")
    brief = root / "Spark" / "信息跟进" / "简报"
    brief.mkdir()
    (brief / "20261122 信息简报.md").write_text("# 简报\n\n## 小结\n\nx\n\n## 原文\n\ny\n", encoding="utf-8")
    (root / "Spark" / "剪藏").mkdir()
    return root


def _snapshot(root):
    out = {}
    for folder, _dirs, names in os.walk(root):
        for n in names:
            with open(os.path.join(folder, n), "rb") as f:
                out[os.path.relpath(os.path.join(folder, n), root)] = f.read()
    return out


SRC = "Spark/信息跟进/Example Lab Blog"


def test_dry_run_touches_nothing_and_reports(vault, capsys, tmp_path):
    before = _snapshot(vault)
    report = tmp_path / "r.md"
    assert mf.main(["--root", str(vault), "--report", str(report)]) == 1   # NoLink 核对不过
    assert _snapshot(vault) == before
    out = capsys.readouterr().out
    text = report.read_text(encoding="utf-8")
    assert text in out
    assert "- 要改写：3 篇" in text
    assert "CRLF 换行 1" in text
    assert "核对不过、没改：1 篇（其中没有原文链接 1 篇）" in text
    assert "20261120_NoLink.md" in text and "body_of" in text
    assert "受影响：1 篇（其中划线落在这种行上的 1 篇）" in text and "① ==短标题==" in text
    assert "```diff" in text and ("标" + "注") not in text   # 用词：笔记
    assert "Example Lab Blog.md" not in text and "简报" not in text and ".hidden" not in text


def test_apply_journal_times_idempotent(vault, tmp_path):
    rel = f"{SRC}/20261117_Bread.md"
    full = vault / rel
    os.utime(full, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    manifest = (vault / SRC / ".manifest.json").read_bytes()
    brief = (vault / "Spark/信息跟进/简报/20261122 信息简报.md").read_bytes()
    cache = tmp_path / "cable.json"
    cache.write_text(json.dumps({rel: "x", "other": "y"}), encoding="utf-8")
    assert mf.main(["--root", str(vault), "--apply", "--cable-cache", str(cache)]) == 1
    new = full.read_text(encoding="utf-8")
    assert fm.is_new_format(new)
    assert os.stat(full).st_mtime_ns == 1_700_000_000_000_000_000
    journal = json.loads((vault / "Spark/剪藏/.renames.json").read_text(encoding="utf-8"))
    sha = lambda s: hashlib.sha256(s.encode()).hexdigest()   # noqa: E731
    assert journal["rewritten"][rel] == {"before": [sha(OLD)], "after": sha(new)}
    assert len(journal["rewritten"]) == 3
    assert clips.migrated_from(str(vault), rel, sha(OLD), new.encode())
    assert (vault / SRC / ".manifest.json").read_bytes() == manifest
    assert (vault / "Spark/信息跟进/简报/20261122 信息简报.md").read_bytes() == brief
    assert (vault / SRC / "20261119_CRLF.md").read_bytes() == OLD.replace("\n", "\r\n").encode()
    assert "想法。" in (vault / SRC / "20261120_NoLink.md").read_text(encoding="utf-8") and \
        "## 小结" in (vault / SRC / "20261120_NoLink.md").read_text(encoding="utf-8")
    assert json.loads(cache.read_text(encoding="utf-8")) == {"other": "y"}
    assert not (vault / "Spark/剪藏" / ".migrate-times.lock").exists()
    # 第二次：零改动
    snap = _snapshot(vault)
    plan = mf.build(str(vault))
    assert plan.empty
    assert mf.main(["--root", str(vault), "--apply"]) == 1
    assert _snapshot(vault) == snap


@pytest.mark.parametrize("k", [0, 1, 2])
def test_interrupted_apply_converges(vault, tmp_path, monkeypatch, k):
    clean = tmp_path / "clean"
    shutil.copytree(vault, clean)
    mf.main(["--root", str(clean), "--apply"])
    calls = {"n": 0}
    real = mf._write

    def flaky(full, text):
        if calls["n"] >= k:
            raise KeyboardInterrupt("停电")
        calls["n"] += 1
        real(full, text)

    monkeypatch.setattr(mf, "_write", flaky)
    with pytest.raises(KeyboardInterrupt):
        mf.main(["--root", str(vault), "--apply"])
    journal = json.loads((vault / "Spark/剪藏/.renames.json").read_text(encoding="utf-8"))
    assert len(journal["rewritten"]) == 3, "改写之前整个计划已经记进迁移记录"
    monkeypatch.setattr(mf, "_write", real)
    mf.main(["--root", str(vault), "--apply"])

    def norm(snap):
        out = dict(snap)
        key = os.path.join("Spark", "剪藏", ".renames.json")
        out[key] = json.loads(out[key])
        return out

    assert norm(_snapshot(vault)) == norm(_snapshot(clean))
    assert mf.build(str(vault)).empty


def test_refuses_while_server_listens(vault, monkeypatch, capsys):
    monkeypatch.setattr(mf, "server_running", lambda port=mf.SERVER_PORT: True)
    before = _snapshot(vault)
    assert mf.main(["--root", str(vault), "--apply"]) == 3
    assert _snapshot(vault) == before
    assert "端口有人在听" in capsys.readouterr().err
    assert mf.main(["--root", str(vault)]) == 1   # 只列计划照样能跑
    assert mf.main(["--root", str(vault), "--apply", "--allow-running-server"]) == 1
    assert fm.is_new_format((vault / SRC / "20261117_Bread.md").read_text(encoding="utf-8"))


def test_lock_blocks_second_apply(vault):
    lock = vault / "Spark/剪藏/.migrate-times.lock"
    lock.write_text("1 x\n")
    before = _snapshot(vault)
    assert mf.main(["--root", str(vault), "--apply"]) == 4
    assert _snapshot(vault) == before


def test_root_required_and_must_be_vault(tmp_path):
    with pytest.raises(SystemExit):
        mf.main([])
    assert mf.main(["--root", str(tmp_path)]) == 2


def test_changed_after_plan_not_written(vault):
    plan = mf.build(str(vault))
    rel = f"{SRC}/20261117_Bread.md"
    (vault / rel).write_text(OLD + "\n手改\n", encoding="utf-8")
    mf.apply(str(vault), plan)
    assert (vault / rel).read_text(encoding="utf-8").endswith("手改\n")
    assert any("列计划之后被改过" in p for p in plan.problems)


def test_symlinks_not_followed(vault, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "20261117_Out.md").write_text(OLD, encoding="utf-8")
    os.symlink(outside, vault / "Spark/信息跟进/Linked")
    os.symlink(outside / "20261117_Out.md", vault / SRC / "20261130_Link.md")
    plan = mf.build(str(vault))
    assert (f"{mf.TRACK}/Linked", mf.SYMLINK) in plan.skipped
    assert (f"{SRC}/20261130_Link.md", mf.SYMLINK) in plan.skipped
    assert not any("Linked/" in r or "Link.md" in r for r in plan.writes)
    mf.main(["--root", str(vault), "--apply"])
    assert (outside / "20261117_Out.md").read_text(encoding="utf-8") == OLD
    text = mf.render_report(plan)
    assert "符号链接、没跟进去：2 个" in text


def test_apply_refuses_write_outside_root(vault, tmp_path):
    plan = mf.build(str(vault))
    rel = f"{SRC}/20261117_Bread.md"
    outside = tmp_path / "elsewhere.md"
    outside.write_text(OLD, encoding="utf-8")
    os.remove(vault / rel)
    os.symlink(outside, vault / rel)   # 列计划之后被换成了符号链接
    mf.apply(str(vault), plan)
    assert outside.read_text(encoding="utf-8") == OLD
    assert any("符号链接" in p for p in plan.problems)


def test_rows_read_the_subscription_manifest_and_report_a_corrupt_one(tmp_path):
    folder = tmp_path / "Spark" / "信息跟进" / "订阅"
    folder.mkdir(parents=True)
    (folder / ".manifest.json").write_text(json.dumps({"entries": {"a": {"relative_path": "x.md", "ok": True}}}))
    plan = mf.Plan()
    assert mf._rows(str(tmp_path), "订阅", plan) == {"x.md": {"relative_path": "x.md", "ok": True}}
    assert not plan.problems
    (folder / ".manifest.json").write_text("{坏的")
    assert mf._rows(str(tmp_path), "订阅", plan) == {} and plan.problems
