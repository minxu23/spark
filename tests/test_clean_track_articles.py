"""tools/clean_track_articles.py：清理已有信息文章的页头页尾杂项。只在临时笔记库里跑，备份目录指到 tmp_path。"""

import fcntl
import json
import os

import pytest

from core import manifest as core_manifest
from core import vault_events
from tools import clean_track_articles as tool

SUB = "example.com"

HEAD = """---
title: My Great Post
source: example.com
url: https://example.com/p
published: 2026-01-01
clipped: 2026-01-02
tldr: 一句话说明。
---

# My Great Post

- 来源：example.com
- 发表：2026-01-01

## 摘要

一句话说明。

要点在这里。

## 正文

"""

P1 = ("The first paragraph is long enough to be real body text and it carries on for a while, "
      "explaining what the post is about in some detail.")
P2 = ("The second paragraph keeps going with more real content, so the article has a proper body "
      "that the trimming rules will keep.")

TAIL = """

[阅读原文](https://example.com/p)

## 读后感

写得好。

[^note-1]: 我的批注
"""


def body(*blocks: str) -> str:
    return "\n\n".join(blocks)


CLEAN_BODY = body(P1, "> 第一段的译文。", P2, "> 第二段的译文。")
DIRTY_BODY = body("**My Great Post**", "> **我的好文章**", P1, "> 第一段的译文。", P2, "> 第二段的译文。",
                  "Subscribe now", "> 立即订阅")


def make_vault(tmp_path, files: dict) -> str:
    vault = tmp_path / "vault"
    folder = vault / "Spark" / "信息" / SUB
    folder.mkdir(parents=True)
    for name, text in files.items():
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        os.utime(p, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    return str(vault)


def art_path(vault: str, name: str) -> str:
    return os.path.join(vault, "Spark", "信息", SUB, name)


def read(vault: str, name: str) -> str:
    with open(art_path(vault, name), encoding="utf-8") as f:
        return f.read()


def snapshot(root: str) -> dict:
    out = {}
    for dp, _ds, fs in os.walk(root):
        for f in fs:
            p = os.path.join(dp, f)
            with open(p, "rb") as fh:
                out[p] = (fh.read(), os.stat(p).st_mtime_ns)
    return out


def run(tmp_path, vault, **kw):
    kw.setdefault("backup_dir", str(tmp_path / "backup"))
    kw.setdefault("locks_dir", str(tmp_path / "locks"))
    return tool.run(vault, [SUB], **kw)


def sub_of(rep):
    return rep["subs"][0]


# ---------------------------------------------------------------- 一篇

def test_footer_box_goes_with_its_translation(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    assert (s["changed"], s["written"], s["dropped_blocks"]) == (1, 1, 2)
    got = read(vault, "a.md")
    assert "Subscribe now" not in got and "立即订阅" not in got
    assert "**My Great Post**" not in got and "我的好文章" not in got
    assert got == HEAD + CLEAN_BODY + TAIL


def test_outside_body_is_untouched(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    run(tmp_path, vault, apply=True)
    got = read(vault, "a.md")
    assert got.startswith(HEAD)   # 文件头、摘要
    assert got.endswith(TAIL)     # 阅读原文、读后感、批注定义


def test_group_with_notes_is_kept_and_reported(tmp_path):
    marked = body("**My Great Post**", "> **我的好文章**", P1, "> 第一段的译文。", P2, "> 第二段的译文。",
                  "Subscribe now", "> ==立即订阅==[^note-1]")
    vault = make_vault(tmp_path, {"a.md": HEAD + marked + TAIL})
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    got = read(vault, "a.md")
    assert "Subscribe now\n\n> ==立即订阅==[^note-1]" in got   # 有笔记的那组留着
    assert "**My Great Post**" not in got                     # 别的照去
    assert [g["text"] for k in s["kept_notes"] for g in k["groups"]] == ["Subscribe now"]


def test_highlight_in_original_block_is_kept(tmp_path):
    related = "- [Other post](https://example.com/o) ==好的=="
    marked = body(P1, "> 第一段的译文。", P2, "> 第二段的译文。", P1 + " Again.", "> 第三段。",
                  "## Related posts", "> ## 相关文章", related, "> - 别的文章")
    vault = make_vault(tmp_path, {"a.md": HEAD + marked + TAIL})
    rep = run(tmp_path, vault, apply=True)
    got = read(vault, "a.md")
    assert "## Related posts" not in got and "相关文章" not in got   # 页尾那一截照去
    assert related + "\n\n> - 别的文章" in got                      # 原文块里有划线的那组留着
    kept = sub_of(rep)["kept_notes"]
    assert [g["text"] for g in kept[0]["groups"]] == [related]


def test_misaligned_article_is_left_alone(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    real = tool.split_groups

    def merged(b, pair):   # 原文块里夹着空行：重新切出来的块数对不上
        g = real(b, pair)
        return [[g[0][0] + "\n\n" + g[1][0], g[1][1]]] + g[2:]
    monkeypatch.setattr(tool, "split_groups", merged)
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    assert s["misaligned"] and s["misaligned"][0]["file"] == "a.md"
    assert s["written"] == 0
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_old_format_overview_dot_and_subfolder_are_skipped(tmp_path):
    old = ("---\ntitle: Old\nurl: https://example.com/o\n---\n\n# Old\n\n## 小结\n\n小结\n\n## 原文\n\n"
           "**Old**\n\nSubscribe now\n")
    vault = make_vault(tmp_path, {"old.md": old, f"{SUB}.md": HEAD + DIRTY_BODY + TAIL,
                                  ".hidden.md": HEAD + DIRTY_BODY + TAIL,
                                  "notes/x.md": HEAD + DIRTY_BODY + TAIL})
    before = snapshot(vault)
    rep = run(tmp_path, vault, apply=True)
    assert snapshot(vault) == before
    reasons = {x["file"]: x["reason"] for x in sub_of(rep)["skipped"]}
    assert reasons["old.md"] == "旧写法"
    assert reasons[f"{SUB}.md"] == "总览页"
    assert reasons[".hidden.md"] == "点开头的文件"
    assert "notes/" in reasons


def test_article_without_read_original_is_skipped(tmp_path):
    text = HEAD + DIRTY_BODY + "\n\n## 读后感\n\n写得好。\n"
    vault = make_vault(tmp_path, {"a.md": text})
    rep = run(tmp_path, vault, apply=True)
    assert read(vault, "a.md") == text
    assert "阅读原文" in sub_of(rep)["skipped"][0]["reason"]


def test_chinese_quote_is_not_treated_as_translation(tmp_path):
    zh = ("这是一篇中文文章的第一段，内容足够长，讲的是一件正经事情，后面还有很多很多的字来凑够长度，"
          "确保它是正文而不是杂项。")
    zh_body = body(zh, "> 这是文章自己引用的一段话，不是译文。", "第二段也是正文，继续讲下去，内容依然是正经的文字。")
    vault = make_vault(tmp_path, {"a.md": HEAD + zh_body + TAIL})
    run(tmp_path, vault, apply=True)
    assert read(vault, "a.md") == HEAD + zh_body + TAIL


# ---------------------------------------------------------------- 安全

def test_mtime_is_kept(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    before = os.stat(art_path(vault, "a.md")).st_mtime_ns
    run(tmp_path, vault, apply=True)
    assert read(vault, "a.md") != HEAD + DIRTY_BODY + TAIL
    assert os.stat(art_path(vault, "a.md")).st_mtime_ns == before


def test_second_run_changes_nothing(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL, "b.md": HEAD + CLEAN_BODY + TAIL})
    run(tmp_path, vault, apply=True)
    after = snapshot(vault)
    rep = run(tmp_path, vault, apply=True, backup_dir=str(tmp_path / "backup2"))
    assert sub_of(rep)["changed"] == 0
    assert snapshot(vault) == after
    assert not os.path.exists(tmp_path / "backup2")


def test_changed_before_write_is_not_written(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    edited = HEAD + DIRTY_BODY + TAIL + "\n用户刚加的一行\n"

    def edit(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(edited)
    monkeypatch.setattr(tool, "_before_write", edit)
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    assert s["written"] == 0 and "写前核对" in s["write_failed"][0]["reason"]
    assert read(vault, "a.md") == edited
    # 备份是在核对之前拷的：备份里是第一次读到的内容
    assert (tmp_path / "backup" / "信息" / SUB / "a.md").read_text(encoding="utf-8") == HEAD + DIRTY_BODY + TAIL


def test_touched_before_write_is_not_written(tmp_path, monkeypatch):
    """内容一样、只是修改时间变了（同步刚碰过）：也不写。"""
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    monkeypatch.setattr(tool, "_before_write", lambda path: os.utime(path, ns=(1, 1_700_000_000_000_000_000)))
    rep = run(tmp_path, vault, apply=True)
    assert sub_of(rep)["written"] == 0 and "写前核对" in sub_of(rep)["write_failed"][0]["reason"]
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_dry_run_writes_nothing(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    before = snapshot(vault)
    rep = run(tmp_path, vault)   # 不带 apply
    assert sub_of(rep)["changed"] == 1 and sub_of(rep)["written"] == 0
    assert snapshot(vault) == before
    assert not os.path.exists(tmp_path / "backup")


def test_backup_keeps_path_below_spark(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    run(tmp_path, vault, apply=True)
    bak = tmp_path / "backup" / "信息" / SUB / "a.md"
    assert bak.read_text(encoding="utf-8") == HEAD + DIRTY_BODY + TAIL


def test_backup_failure_means_no_write(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    blocker = tmp_path / "backup"
    blocker.write_text("不是目录")   # 备份目录建不起来
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    assert s["written"] == 0 and "备份" in s["write_failed"][0]["reason"]
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_apply_needs_backup_dir_outside_vault(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    before = snapshot(vault)
    with pytest.raises(ValueError):
        tool.run(vault, [SUB], apply=True, locks_dir=str(tmp_path / "l"))
    with pytest.raises(ValueError):
        tool.run(vault, [SUB], apply=True, backup_dir=os.path.join(vault, "备份"), locks_dir=str(tmp_path / "l"))
    with pytest.raises(SystemExit):
        tool.main(["--vault", vault, "--subs", SUB, "--report", str(tmp_path / "r"), "--apply"])
    assert snapshot(vault) == before
    rep = tool.run(vault, [SUB], locks_dir=str(tmp_path / "l"))   # 只出报告不要备份目录
    assert rep["backup_dir"] is None


def test_busy_folder_is_skipped(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    folder = os.path.join(vault, "Spark", "信息", SUB)
    locks = str(tmp_path / "locks")
    lock_file = core_manifest._lock_file(core_manifest.lock_key(folder), locks)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)   # 另一个打开的文件拿着同一把锁（服务端正在写这个订阅）
    try:
        rep = run(tmp_path, vault, apply=True, lock_wait=0.3)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert "锁" in sub_of(rep)["error"]
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_notifies_once_as_edit(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    with vault_events.record() as rec:
        run(tmp_path, vault, apply=True)
    assert rec == [("cleanup", "edit")]
    with vault_events.record() as rec:
        run(tmp_path, vault, apply=True, backup_dir=str(tmp_path / "b2"))
    assert rec == []


def test_main_writes_both_reports(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    out = tmp_path / "report"
    tool.main(["--vault", vault, "--subs", SUB, "--report", str(out), "--locks-dir", str(tmp_path / "locks")])
    names = sorted(os.listdir(out))
    assert [n.rsplit(".", 1)[1] for n in names] == ["json", "md"]
    data = json.loads((out / names[0]).read_text(encoding="utf-8"))
    assert data["apply"] is False and data["subs"][0]["files"][0]["file"] == "a.md"
    md = (out / names[1]).read_text(encoding="utf-8")
    assert "Subscribe now" in md and "只出报告" in md
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_translation_equal_to_original_goes_with_it(tmp_path):
    """译出来跟原文一样、没有汉字的「> 」块也是译文：原文去掉时一起去掉，不留单独一块到下次再去。"""
    same = body("**My Great Post**", "> **My Great Post**", P1, "> 第一段的译文。", P2, "> 第二段的译文。",
                "Fork on Tangled", "> Fork on Tangled")
    vault = make_vault(tmp_path, {"a.md": HEAD + same + TAIL})
    rep = run(tmp_path, vault, apply=True)
    assert read(vault, "a.md") == HEAD + CLEAN_BODY + TAIL
    assert sub_of(rep)["dropped_blocks"] == 2
    rep = run(tmp_path, vault, apply=True, backup_dir=str(tmp_path / "backup2"))
    assert sub_of(rep)["changed"] == 0


def test_kept_note_group_is_stable_on_rerun(tmp_path):
    marked = body("**My Great Post**", "> **我的好文章**", P1, "> 第一段的译文。", P2, "> 第二段的译文。",
                  "Subscribe now", "> ==立即订阅==[^note-1]")
    vault = make_vault(tmp_path, {"a.md": HEAD + marked + TAIL})
    run(tmp_path, vault, apply=True)
    after = snapshot(vault)
    rep = run(tmp_path, vault, apply=True, backup_dir=str(tmp_path / "backup2"))
    assert sub_of(rep)["changed"] == 0 and len(sub_of(rep)["kept_notes"]) == 1
    assert snapshot(vault) == after


# ---------------------------------------------------------------- 审查补的（每条对应一个原来没被发现的变异）

def test_existing_backup_is_not_overwritten(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    old = tmp_path / "backup" / "信息" / SUB / "a.md"
    old.parent.mkdir(parents=True)
    old.write_text("上一次的备份", encoding="utf-8")
    rep = run(tmp_path, vault, apply=True)
    assert sub_of(rep)["written"] == 0 and "备份位置已经有文件" in sub_of(rep)["write_failed"][0]["reason"]
    assert old.read_text(encoding="utf-8") == "上一次的备份"
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_backup_is_read_back(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})

    def bad_copy(src, dest):   # 拷出来的不完整
        with open(dest, "w", encoding="utf-8") as f:
            f.write("半截")
    monkeypatch.setattr(tool.shutil, "copy2", bad_copy)
    rep = run(tmp_path, vault, apply=True)
    assert sub_of(rep)["written"] == 0 and "读回来" in sub_of(rep)["write_failed"][0]["reason"]
    assert read(vault, "a.md") == HEAD + DIRTY_BODY + TAIL


def test_file_mode_is_kept(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    os.chmod(art_path(vault, "a.md"), 0o600)
    run(tmp_path, vault, apply=True)
    assert read(vault, "a.md") == HEAD + CLEAN_BODY + TAIL
    assert os.stat(art_path(vault, "a.md")).st_mode & 0o777 == 0o600


def test_writes_through_atomic(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    calls = []
    real = tool.atomic.write_text
    monkeypatch.setattr(tool.atomic, "write_text", lambda p, t: (calls.append(p), real(p, t)))
    run(tmp_path, vault, apply=True)
    assert calls == [art_path(vault, "a.md")]
    assert read(vault, "a.md") == HEAD + CLEAN_BODY + TAIL


def test_attr_failure_still_counts_as_written(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})

    real = os.utime
    target = art_path(vault, "a.md")

    def no_utime(path, *a, **k):   # 只有文章本身改不了时间（拷备份时 copy2 也调 utime）
        if path == target:
            raise OSError("不让改时间")
        return real(path, *a, **k)
    monkeypatch.setattr(tool.os, "utime", no_utime)
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    assert s["written"] == 1 and not s["write_failed"]
    assert "已写，属性没写回" in s["attr_failed"][0]["reason"]


def test_crlf_file_is_skipped(tmp_path):
    text = (HEAD + DIRTY_BODY + TAIL).replace("Subscribe now", "Subscribe now\r")   # 只有一处 \r
    vault = make_vault(tmp_path, {"a.md": text})
    rep = run(tmp_path, vault, apply=True)
    assert "CRLF" in sub_of(rep)["skipped"][0]["reason"]
    assert open(art_path(vault, "a.md"), "rb").read() == text.encode("utf-8")


def test_non_utf8_file_is_skipped(tmp_path):
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    p = art_path(vault, "a.md")
    with open(p, "ab") as f:
        f.write(b"\x80")
    before = open(p, "rb").read()
    rep = run(tmp_path, vault, apply=True)
    assert sub_of(rep)["skipped"][0]["reason"] == "不是 UTF-8"
    assert open(p, "rb").read() == before


def test_symlink_and_readonly_are_skipped(tmp_path):
    vault = make_vault(tmp_path, {"ro.md": HEAD + DIRTY_BODY + TAIL})
    outside = tmp_path / "outside.md"
    outside.write_text(HEAD + DIRTY_BODY + TAIL, encoding="utf-8")
    os.symlink(outside, art_path(vault, "link.md"))
    os.chmod(art_path(vault, "ro.md"), 0o444)
    rep = run(tmp_path, vault, apply=True)
    reasons = {x["file"]: x["reason"] for x in sub_of(rep)["skipped"]}
    assert reasons == {"link.md": "符号链接", "ro.md": "没有写权限"}
    assert outside.read_text(encoding="utf-8") == HEAD + DIRTY_BODY + TAIL
    assert os.path.islink(art_path(vault, "link.md"))
    assert read(vault, "ro.md") == HEAD + DIRTY_BODY + TAIL


TAIL3 = [P1, "> 第一段的译文。", P2, "> 第二段的译文。", P1 + " Again.", "> 第三段。", "## Related posts", "> ## 相关文章"]


@pytest.mark.parametrize("item", ["- [Other post](https://example.com/o)[^note-3]",   # 只有批注号
                                  "- [Other post](https://example.com/o)[^1]",        # 文章自己的脚注号
                                  "- [Other post](https://example.com/o) %%记一下%%"])  # Obsidian 注释
def test_footnote_refs_and_comments_count_as_notes(tmp_path, item):
    vault = make_vault(tmp_path, {"a.md": HEAD + body(*TAIL3, item, "> - 别的文章") + TAIL})
    rep = run(tmp_path, vault, apply=True)
    got = read(vault, "a.md")
    assert "## Related posts" not in got and item + "\n\n> - 别的文章" in got
    assert [g["text"] for g in sub_of(rep)["kept_notes"][0]["groups"]] == [item]


def test_multiline_equals_is_not_a_mark():
    """跨行的 ==…== 按 core/annotations 的统一定义不算划线。"""
    assert not tool.has_notes("==first line\ncontinues==")
    assert tool.has_notes("==one line==")


def test_block_with_notes_is_not_reformatted(tmp_path):
    marked = "A real sentence with ==a mark== and a backlink. [↩](https://example.com/p#fnref-1)"
    plain = "Another real sentence with a backlink at the end. [↩](https://example.com/p#fnref-2)"
    text = HEAD + body(P1, "> 一。", marked, "> 带划线的一段。", plain, "> 另一段。", P2, "> 二。") + TAIL
    vault = make_vault(tmp_path, {"a.md": text})
    run(tmp_path, vault, apply=True)
    got = read(vault, "a.md")
    assert marked in got                                                  # 有笔记的块原样
    assert "Another real sentence with a backlink at the end.\n" in got and "fnref-2" not in got   # 别的照整理


def test_drop_set_must_match_trim_markdown_chrome(monkeypatch):
    monkeypatch.setattr(tool, "drop_set", lambda blocks, title: {0, 1})   # 多去了一块正文
    p = tool.plan(HEAD + DIRTY_BODY + TAIL)
    assert p["status"] == "skip" and "不一致" in p["reason"]


def test_outside_of_body_is_checked_before_write(monkeypatch):
    real = tool.clip_compose.replacing_body
    monkeypatch.setattr(tool.clip_compose, "replacing_body",
                        lambda text, b: real(text, b).replace("要点在这里。", "要点被改了。"))
    p = tool.plan(HEAD + DIRTY_BODY + TAIL)
    assert p["status"] == "skip" and "正文以外" in p["reason"]


def test_reflection_inside_body_is_skipped(tmp_path):
    text = HEAD + DIRTY_BODY + "\n\n## 读后感\n\n写得好。" + TAIL.replace("\n\n## 读后感\n\n写得好。", "")
    vault = make_vault(tmp_path, {"a.md": text})
    rep = run(tmp_path, vault, apply=True)
    assert "读后感" in sub_of(rep)["skipped"][0]["reason"]
    assert read(vault, "a.md") == text


def test_chinese_quote_after_dropped_title_stays(tmp_path):
    zh = ("这是一篇中文文章的第一段，内容足够长，讲的是一件正经事情，后面还有很多很多的字来凑够长度，"
          "确保它是正文而不是杂项。")
    src = body("**My Great Post**", "> 文章开头引用的一句话", zh, "第二段也是正文，继续讲下去，内容依然是正经的文字。")
    vault = make_vault(tmp_path, {"a.md": HEAD + src + TAIL})
    run(tmp_path, vault, apply=True)
    got = read(vault, "a.md")
    assert "**My Great Post**" not in got and "> 文章开头引用的一句话" in got


def test_only_one_translation_per_original(tmp_path):
    src = body(P1, "> 第一段的译文。", "Subscribe now", "> 立即订阅", "> 原文自己的一段中文引用。", P2, "> 第二段的译文。")
    vault = make_vault(tmp_path, {"a.md": HEAD + src + TAIL})
    run(tmp_path, vault, apply=True)
    got = read(vault, "a.md")
    assert "Subscribe now" not in got and "立即订阅" not in got
    assert "> 原文自己的一段中文引用。" in got


def test_split_heading_with_translation_is_left_alone():
    joined = "**Blowback\n**For whatever reason the text keeps going right after the heading."
    p = tool.plan(HEAD + body(P1, "> 一。", joined, "> 反冲。不知为何正文紧跟在小标题后面。", P2, "> 二。") + TAIL)
    assert p["status"] == "same"   # 拆开就对不上译文：不动
    p = tool.plan(HEAD + body(P1, "> 一。", joined, P2, "> 二。") + TAIL)
    assert p["status"] == "change" and "**Blowback**\n\nFor whatever reason" in p["new_text"]


def test_tail_with_code_block_is_not_cut():
    src = body(*TAIL3, "```\nprint('this is code in the tail')\n```")
    p = tool.plan(HEAD + src + TAIL)
    assert p["status"] == "same"


# ---------------------------------------------------------------- 要人看

def test_long_sentence_in_cut_needs_review(tmp_path):
    """订阅框在文章中间，后面作者的结尾两段也被切进页尾（timsh.org 那篇）：整篇不写，记进「要人看」。"""
    ending = "I really hope some people find this interesting enough to check at least one app and have fun."
    src = body(P1, "> 一。", P2, "> 二。", P1 + " Again.", "> 三。", "No spam. Unsubscribe anytime.", "> 不发垃圾邮件。",
               ending, "> 我真心希望有人觉得有趣。")
    vault = make_vault(tmp_path, {"a.md": HEAD + src + TAIL})
    out = tmp_path / "report"
    rep = run(tmp_path, vault, apply=True)
    s = sub_of(rep)
    assert s["written"] == 0 and s["review"][0]["file"] == "a.md"
    assert [b["text"] for b in s["review"][0]["blocks"]] == [ending[:120]]
    assert read(vault, "a.md") == HEAD + src + TAIL
    md, _js = tool.write_reports(rep, str(out))
    assert "## 要人看" in open(md, encoding="utf-8").read()


def test_known_chrome_and_nav_copy_pass_the_review_gate():
    assert not tool.needs_review("**My Great Post Has A Long Title Here**", "My Great Post Has A Long Title Here")
    assert not tool.needs_review("Your information will be used in accordance with Google's privacy policy. "
                                 "You may opt out at any time.", "t")
    assert not tool.needs_review("March 26, 2026 Responsibility & Safety", "t")
    assert not tool.needs_review("**01 Studying agents in the wild**", "t", ("**Studying agents in the wild**",))
    assert tool.needs_review("**01 Studying agents in the wild**", "t", ())
    assert tool.needs_review("这是被切掉的一整句中文正文，内容很长很长很长。", "t")
    assert not tool.needs_review("Short line here", "t")


def test_same_size_and_mtime_but_new_content_is_not_written(tmp_path, monkeypatch):
    """就地改了同样长的字、修改时间又被写回去：(大小, 修改时间, inode) 都一样，靠内容核对拦下。"""
    vault = make_vault(tmp_path, {"a.md": HEAD + DIRTY_BODY + TAIL})
    edited = (HEAD + DIRTY_BODY + TAIL).replace("写得好。", "写得妙。")

    def edit(path):
        st = os.stat(path)
        with open(path, "r+", encoding="utf-8") as f:
            f.write(edited)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    monkeypatch.setattr(tool, "_before_write", edit)
    rep = run(tmp_path, vault, apply=True)
    assert sub_of(rep)["written"] == 0 and "写前核对" in sub_of(rep)["write_failed"][0]["reason"]
    assert read(vault, "a.md") == edited
