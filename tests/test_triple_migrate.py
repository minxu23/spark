"""core/triple_migrate.py 和 tools/merge_a16z_triples.py：旧的「一篇存三份」合成剪藏写法。只在临时笔记库里跑。"""

import json
import os

import pytest

from core import annotations, clip_compose, feed_migrate
from core import manifest as core_manifest
from core import triple_migrate as tm
from tools import clean_track_articles as ct
from tools import merge_a16z_triples as tool

FOLDER = "Spark/信息/a16z"
TITLE = "Charts of the Week: So Many Apps, So Little Time"
STEM = "20260918_Charts of the Week So Many Apps, So Little Time"
NOTE_NAME = "20260918 Charts of the Week So Many Apps, So Little Time.md"
URL = "https://www.a16z.news/p/charts-of-the-week-so-many-apps-so"

NOTE = f"""---
节目: "[[a16z]]"
播出: 2026-09-18
嘉宾: ["无"]
话题: ["应用数量", "AI独角兽"]
链接: "{URL}"
---

# {TITLE}

- 发布时间：2026年09月18日
- 收录时间：2026年09月24日

> AI推动应用数量激增但成功者寥寥。

### 本期要点
- 应用数量翻倍，下载量停滞。
- 软件抛售未如预期发生。

### 分段

#### 应用数量暴增
- 新应用发布数量翻倍。

### 观点与分歧
- 作者认为留存才是关键。

---
[整理稿](<../speech/{STEM}.md>) · [完整文字记录](<../transcripts/{STEM}.md>) · [原链接]({URL})
"""

TRANSCRIPT = f"""# {TITLE}

- 所属节目：a16z
- 链接：{URL}
- 时长：约 0:00
- 播出时间：2026-09-18
- 收录时间：2026年09月24日
- 文字记录来源：RSS/Atom 订阅源抓取的文章正文（非语音识别）
- 整理稿见：[{STEM}.md](../speech/{STEM}.md)
- 单集笔记：[打开笔记](<../notes/{NOTE_NAME[:-3]}.md>)

## 文字记录

America | Tech | Opinion | Culture | Charts

App launches have doubled across iOS, Android and Chrome over the last year.

Downloads and retention, however, have barely moved at all since then.

Subscribe now
"""

SPEECH = f"""# {TITLE}

- 所属节目：a16z
- 链接：{URL}
- 时长：约 0:00
- 播出时间：2026-09-18
- 收录时间：2026年09月24日
- 说明：原文为RSS 文章正文，中文为 AI 逐段翻译（原文/中文对照）
- 单集笔记：[打开笔记](<../notes/{NOTE_NAME[:-3]}.md>)

## 演讲稿

America | Tech | Opinion | Culture | Charts

> 美国 | 科技 | 观点 | 文化 | 图表

App launches have doubled across iOS, Android and Chrome over the last year.

> 过去一年，iOS、Android 和 Chrome 上的新应用数量翻了一番。

Downloads and retention, however, have barely moved at all since then.

> 然而下载量和留存率几乎没有变化。

Subscribe now

> 立即订阅
"""

NEW_ARTICLE = """---
title: "Investing in Boltz"
source: "a16z"
url: "https://www.a16z.news/p/investing-in-boltz"
published: 2026-11-18
clipped: 2026-11-23
tldr: "一句话。"
---

# Investing in Boltz

- 来源：a16z

## 摘要

一句话。

## 正文

Body.

[阅读原文](https://www.a16z.news/p/investing-in-boltz)
"""


def _row(rid, speech=True, rel=None):
    return {"rank": 1, "entry": {"id": rid, "title": TITLE, "url": URL, "publish_date": "20260918"},
            "ok": True, "error": None, "relative_path": rel or f"transcripts/{STEM}.md",
            "speech_relative_path": f"speech/{STEM}.md" if speech else None,
            "summary": {"tldr": "x", "body": "y"}, "truncated": False, "updated_at": "2026-09-24T15:43:57",
            "note_relative_path": f"notes/{NOTE_NAME}",
            **({"speech_en_relative_path": None, "speech_lang_mode": "bilingual"} if speech else {})}


@pytest.fixture(autouse=True)
def _no_server(monkeypatch):
    """本机 8760 可能真有服务在听：默认当没有，要测端口的用例自己换。"""
    monkeypatch.setattr(tool, "server_running", lambda port=0: False)


def make_vault(tmp_path, note=NOTE, transcript=TRANSCRIPT, speech=SPEECH, extra=None, tags=None, rows=None):
    vault = tmp_path / "vault"
    folder = vault / FOLDER
    for sub in ("notes", "transcripts", "speech"):
        (folder / sub).mkdir(parents=True, exist_ok=True)
    (folder / "notes" / NOTE_NAME).write_text(note, encoding="utf-8")
    (folder / "transcripts" / f"{STEM}.md").write_text(transcript, encoding="utf-8")
    if speech is not None:
        (folder / "speech" / f"{STEM}.md").write_text(speech, encoding="utf-8")
    os.utime(folder / "notes" / NOTE_NAME, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    for name, text in (extra or {}).items():
        (folder / name).write_text(text, encoding="utf-8")
    entries = rows if rows is not None else {"c8ba9982c4cd8b99": _row("c8ba9982c4cd8b99", speech is not None)}
    (folder / ".manifest.json").write_text(json.dumps({"entries": entries, "content_type": "series"},
                                                      ensure_ascii=False), encoding="utf-8")
    (vault / "Spark" / "剪藏").mkdir(parents=True, exist_ok=True)
    (vault / "Spark" / "剪藏" / ".renames.json").write_text('{"renames": {}, "rewritten": {}}', encoding="utf-8")
    t = {"version": 1, "aliases": {}, "kinds": {}, "docs": tags if tags is not None else
         {f"信息/a16z/notes/{NOTE_NAME}": ["a16z", "AI消费应用"]}, "sources": {}}
    (vault / "Spark" / ".tags.json").write_text(json.dumps(t, ensure_ascii=False), encoding="utf-8")
    return vault


def run(tmp_path, vault, apply=True, **kw):
    kw.setdefault("backup_dir", str(tmp_path / "backup"))
    kw.setdefault("locks_dir", str(tmp_path / "locks"))
    return tool.run(str(vault), FOLDER, apply=apply, **kw)


def folder_of(vault):
    return vault / FOLDER


def merged(note=NOTE, transcript=TRANSCRIPT, speech=SPEECH, tags=None):
    return tm.merge(note, transcript, speech, source="a16z", tags=tags, trim=ct.plan)


def check(res):
    return tm.verify(res, fix=ct._fix_block, split=ct.split_groups, trim=ct.plan, drop=ct.drop_set)


# ---------------------------------------------------------------- 合成

def test_three_files_merge_into_clip_format():
    res = merged(tags=["a16z"])
    t = res.text
    assert check(res) == []
    assert feed_migrate.is_new_format(t)
    head = t.split("\n---\n", 1)[0]
    assert f'title: "{TITLE}"' in head and 'source: "a16z"' in head and f'url: "{URL}"' in head
    assert "published: 2026-09-18" in head and "clipped: 2026-09-24" in head
    assert 'tldr: "AI推动应用数量激增但成功者寥寥。"' in head and 'tags: ["a16z"]' in head
    assert "嘉宾" not in t and "节目:" not in t and "话题" not in t
    assert f"# {TITLE}\n\n- 来源：a16z\n- 发布时间：2026年09月18日\n- 收录时间：2026年09月24日\n\n## 摘要\n\n" \
           "AI推动应用数量激增但成功者寥寥。\n\n### 要点\n" in t
    assert "### 本期要点" not in t and "### 观点与分歧\n- 作者认为留存才是关键。" in t
    assert "[整理稿]" not in t and "所属节目" not in t and "单集笔记" not in t and "## 演讲稿" not in t
    body = clip_compose.body_of(t)
    assert body.startswith("America | Tech | Opinion | Culture | Charts\n\n> 美国")   # 规则不认的不删
    assert "> 然而下载量和留存率几乎没有变化。" in body
    assert "Subscribe now" not in body and "立即订阅" not in body                      # 杂项连译文一起去掉
    assert t.endswith(f"\n\n[阅读原文]({URL})\n")
    assert res.body_from == "speech" and res.trim["status"] == "change"


def test_two_files_use_transcript_body():
    res = merged(speech=None)
    assert check(res) == []
    body = clip_compose.body_of(res.text)
    assert res.body_from == "transcripts"
    assert body == ("America | Tech | Opinion | Culture | Charts\n\n"
                    "App launches have doubled across iOS, Android and Chrome over the last year.\n\n"
                    "Downloads and retention, however, have barely moved at all since then.")
    assert "tags:" not in res.text


def test_summary_text_is_unchanged_except_two_edits():
    res = merged()
    _h, summary = feed_migrate._new_parts(res.text)
    old = NOTE.split("- 收录时间：2026年09月24日\n\n", 1)[1].split("\n\n---\n[整理稿]")[0]
    want = old.replace("> AI推动", "AI推动", 1).replace("### 本期要点", "### 要点")
    assert summary.strip("\n") == want


# ---------------------------------------------------------------- 笔记跟着搬

TR_MARKED = TRANSCRIPT.replace("barely moved at all", "==barely moved at all==[^note-1]") \
    .replace("- 时长：约 0:00", "- 时长：==约 0:00==") \
    .replace("Subscribe now\n", "Subscribe now\n\n[^note-1]: 文字记录里的批注\n")
SP_MARKED = SPEECH.replace("> 过去一年，iOS", "> ==过去一年==[^note-2]，iOS") + "\n[^note-2]: 对照稿里的批注\n"


def test_notes_from_all_three_files_are_carried():
    note = NOTE.replace("- 应用数量翻倍，下载量停滞。", "- ==应用数量翻倍==[^note-1]，下载量停滞。") \
        + "\n## 读后感\n\n值得再看。\n\n[^note-1]: 摘要里的批注\n"
    res = merged(note=note, transcript=TR_MARKED, speech=SP_MARKED)
    assert check(res) == []
    t = res.text
    defs = annotations.note_defs(t)
    assert sorted(defs.values()) == ["对照稿里的批注", "摘要里的批注", "文字记录里的批注"]
    assert len(defs) == 3                                              # 撞号的换成了新号
    assert "- ==应用数量翻倍==[^note-1]，下载量停滞。" in t                 # 摘要里的原处留着
    body = clip_compose.body_of(t)
    assert "==barely moved at all==[^note-" in body                     # transcripts 的划线划到新正文上
    assert "> ==过去一年==[^note-3]，iOS" in body                        # speech 的原处留着（撞号，换成 3）
    assert "## 以前的划线" in t and "- ==约 0:00==" in t                  # 说明行上的进「以前的划线」
    assert annotations.reflection(t) == "值得再看。"
    assert res.moved_notes == 3 + 3 + 1 + 1                            # 3 处正文划线 + 3 条定义 + 读后感 + 说明行划线
    items = sorted(it["mark"] for it in annotations.reading_note(t)["items"])
    assert items == sorted(["应用数量翻倍", "barely moved at all", "过去一年", "约 0:00"])


def test_transcript_mark_not_in_new_body_goes_to_carried():
    # 空白不一样：段落算在 speech 里（空白折叠后比），划的字原样在新正文里找不到
    tr = TRANSCRIPT.replace("Downloads and retention", "==Downloads and  retention==")
    res = merged(transcript=tr)
    assert check(res) == []
    assert "\n## 以前的划线\n" in res.text and "- ==Downloads and  retention==" in res.text
    assert res.carried == 1


def test_star_and_later_flags_are_kept():
    note = NOTE.replace('链接: "', 'starred: true\nlater: "2026-10-01T10:00:00+01:00"\n链接: "', 1)
    res = merged(note=note)
    assert check(res) == []
    assert annotations.is_starred(res.text) and annotations.later_value(res.text) == "2026-10-01T10:00:00+01:00"


@pytest.mark.parametrize("note,tr,sp,why", [
    (NOTE, TRANSCRIPT.replace("barely moved", "barely %%comment%% moved"), SPEECH, "%% 注释"),
    (NOTE + "\n## 读后感\n\n一。\n", TRANSCRIPT, SPEECH + "\n## 读后感\n\n二。\n", "读后感"),
    (NOTE, TRANSCRIPT.replace("and Chrome over", "and ==Chrome== over"), SPEECH, "不止一次"),
    (NOTE.replace("[原链接]", "==[原链接]=="), TRANSCRIPT, SPEECH, "文末链接行"),
    (NOTE, TRANSCRIPT + "\n## 附录\n\nx\n", SPEECH, "认不出的小节"),
    (NOTE.replace("> AI推动", "AI推动"), TRANSCRIPT, SPEECH, "一句话"),
    (NOTE, TRANSCRIPT.replace("barely moved", "barely [^note-3] moved"), SPEECH, "没挂在划线上"),
    (NOTE.replace('链接: "', 'later: "a"\n链接: "', 1), TRANSCRIPT,
     "---\nlater: \"b\"\n---\n" + SPEECH, "不一样"),
    (NOTE.replace('话题:', '作者: "x"\n话题:'), TRANSCRIPT, SPEECH, "认不出的一行"),
    (NOTE.replace("\n", "\r\n"), TRANSCRIPT, SPEECH, "CRLF"),
])
def test_unsure_cases_need_review(note, tr, sp, why):
    with pytest.raises(tm.Review, match=why):
        merged(note=note, transcript=tr, speech=sp)


def test_renumber_keeps_first_file_ids():
    out, maps = tm.renumber(["a[^note-1]", None, "b[^note-1][^note-2]\n[^note-1]: x\n[^note-2]: y"])
    assert out[0] == "a[^note-1]" and out[1] is None
    assert maps[2] == {1: 3} and out[2] == "b[^note-3][^note-2]\n[^note-3]: x\n[^note-2]: y"


def test_verify_catches_lost_mark():
    res = merged(transcript=TR_MARKED.replace("[^note-1]: 文字记录里的批注\n", ""))
    res.text = res.text.replace("==barely moved at all==", "barely moved at all")
    assert any("划线" in b for b in check(res))


def test_verify_catches_added_mark():
    res = merged()
    res.text = res.text.replace("have barely moved", "have ==barely== moved")
    assert any("划线变了" in b for b in check(res))


def test_verify_catches_lost_loose_note_def():
    note = NOTE + "\n[^note-5]: 没挂在划线上的批注\n"
    res = merged(note=note)
    assert check(res) == [] and annotations.note_defs(res.text) == {5: "没挂在划线上的批注"}
    res.text = res.text.replace("\n[^note-5]: 没挂在划线上的批注\n", "\n")
    assert any("批注定义" in b for b in check(res))


def test_verify_catches_changed_body():
    res = merged()
    res.text = res.text.replace("have barely moved", "have moved")
    assert any("对不上" in b for b in check(res))


def test_verify_catches_changed_summary():
    res = merged()
    res.text = res.text.replace("- 软件抛售未如预期发生。", "- 软件抛售发生了。")
    assert any("摘要" in b for b in check(res))


# ---------------------------------------------------------------- 文件名、处理记录、改名记录

def test_new_name_is_transcript_name_and_manifest_row_is_updated(tmp_path):
    vault = make_vault(tmp_path)
    renames_before = (vault / "Spark" / "剪藏" / ".renames.json").read_bytes()
    tags_before = (vault / "Spark" / ".tags.json").read_bytes()
    plan = run(tmp_path, vault)
    assert plan["written"] == 1
    folder = folder_of(vault)
    new = folder / f"{STEM}.md"                       # 同 filenames.sanitize_filename(标题, 80)：冒号去掉、空白并成一个
    assert new.is_file()
    from core import filenames
    assert f"20260918_{filenames.sanitize_filename(TITLE, 80)}.md" == new.name
    row = core_manifest.load(str(folder))["entries"]["c8ba9982c4cd8b99"]
    assert row["relative_path"] == new.name and row["speech_relative_path"] is None
    for k in ("note_relative_path", "speech_en_relative_path", "speech_lang_mode"):
        assert k not in row
    assert row["entry"]["url"] == URL and row["summary"] == {"tldr": "x", "body": "y"}
    assert (vault / "Spark" / "剪藏" / ".renames.json").read_bytes() == renames_before
    assert (vault / "Spark" / ".tags.json").read_bytes() == tags_before
    assert os.stat(new).st_mtime_ns == 1_700_000_000_000_000_000   # 修改时间用 notes 的
    assert 'tags: ["a16z", "AI消费应用"]' in new.read_text(encoding="utf-8")


def test_old_files_move_to_backup_with_same_paths(tmp_path):
    vault = make_vault(tmp_path)
    run(tmp_path, vault)
    folder = folder_of(vault)
    back = tmp_path / "backup" / FOLDER
    assert (back / "notes" / NOTE_NAME).read_text(encoding="utf-8") == NOTE
    assert (back / "transcripts" / f"{STEM}.md").read_text(encoding="utf-8") == TRANSCRIPT
    assert (back / "speech" / f"{STEM}.md").read_text(encoding="utf-8") == SPEECH
    assert not any(list((folder / s).iterdir()) for s in ("notes", "transcripts", "speech"))
    assert all((folder / s).is_dir() for s in ("notes", "transcripts", "speech"))   # 空文件夹留着


def test_two_files_apply(tmp_path):
    vault = make_vault(tmp_path, speech=None)
    plan = run(tmp_path, vault)
    assert plan["written"] == 1 and tool.summary_counts(plan)["two"] == 1
    assert not (tmp_path / "backup" / FOLDER / "speech").exists()


def test_existing_new_article_with_same_link_is_skipped(tmp_path):
    other = NEW_ARTICLE.replace("https://www.a16z.news/p/investing-in-boltz", URL + "/?utm_source=x")
    vault = make_vault(tmp_path, extra={"20260918_Other name.md": other})
    plan = run(tmp_path, vault)
    item = plan["items"][0]
    assert item["status"] == tool.SKIP and tool.EXISTING in item["reason"] and "Other name" in item["reason"]
    folder = folder_of(vault)
    assert (folder / "notes" / NOTE_NAME).read_text(encoding="utf-8") == NOTE
    assert not (folder / f"{STEM}.md").exists()
    assert core_manifest.load(str(folder))["entries"]["c8ba9982c4cd8b99"]["note_relative_path"]
    assert "已有新写法" in tool.report_markdown(plan)


def test_review_case_is_not_written(tmp_path):
    vault = make_vault(tmp_path, transcript=TRANSCRIPT.replace("barely moved", "barely %%c%% moved"))
    plan = run(tmp_path, vault)
    assert plan["items"][0]["status"] == tm.REVIEW and plan["written"] == 0
    assert (folder_of(vault) / "transcripts" / f"{STEM}.md").exists()
    assert not (folder_of(vault) / f"{STEM}.md").exists()


def test_row_mismatch_needs_review(tmp_path):
    rows = {"x": dict(_row("x"), speech_relative_path="speech/other.md")}
    vault = make_vault(tmp_path, rows=rows)
    plan = run(tmp_path, vault)
    assert plan["items"][0]["status"] == tm.REVIEW and "对不上" in plan["items"][0]["reason"]


def test_rerun_changes_nothing(tmp_path):
    vault = make_vault(tmp_path)
    run(tmp_path, vault)
    folder = folder_of(vault)
    snap = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    plan = run(tmp_path, vault, backup_dir=str(tmp_path / "backup2"))
    assert tool.summary_counts(plan)["to_merge"] == 0 and plan["written"] == 0
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == snap
    assert ct.plan((folder / f"{STEM}.md").read_text(encoding="utf-8"))["status"] == "same"


def test_resume_after_new_file_written(tmp_path):
    vault = make_vault(tmp_path)
    plan = run(tmp_path, vault, apply=False)
    (folder_of(vault) / f"{STEM}.md").write_text(plan["items"][0]["result"].text, encoding="utf-8")
    plan = run(tmp_path, vault)
    assert plan["items"][0]["status"] == tool.RESUME and plan["written"] == 1
    assert not (folder_of(vault) / "notes" / NOTE_NAME).exists()
    row = core_manifest.load(str(folder_of(vault)))["entries"]["c8ba9982c4cd8b99"]
    assert row["relative_path"] == f"{STEM}.md"


def test_resume_after_row_updated(tmp_path):
    vault = make_vault(tmp_path)
    plan = run(tmp_path, vault, apply=False)
    folder = folder_of(vault)
    (folder / f"{STEM}.md").write_text(plan["items"][0]["result"].text, encoding="utf-8")
    m = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    tool._new_row(m["entries"]["c8ba9982c4cd8b99"], f"{STEM}.md")
    (folder / ".manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    plan = run(tmp_path, vault)
    assert plan["items"][0]["status"] == tool.RESUME and plan["written"] == 1
    assert (tmp_path / "backup" / FOLDER / "notes" / NOTE_NAME).exists()


def test_file_changed_before_write_is_not_written(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    manifest_before = (folder / ".manifest.json").read_bytes()

    def edit(item):
        p = folder / "speech" / f"{STEM}.md"
        p.write_text(SPEECH + "\n手机上刚加的一行\n", encoding="utf-8")
    monkeypatch.setattr(tool, "_before_write", edit)
    plan = run(tmp_path, vault)
    assert plan["written"] == 0 and "跟算的时候不一样" in plan["items"][0]["write_failed"]
    assert not (folder / f"{STEM}.md").exists()
    assert (folder / ".manifest.json").read_bytes() == manifest_before
    assert (folder / "notes" / NOTE_NAME).exists()


def test_same_size_same_mtime_edit_is_caught(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)

    def edit(item):
        p = folder / "notes" / NOTE_NAME
        st = os.stat(p)
        p.write_text(NOTE.replace("翻倍", "加倍"), encoding="utf-8")   # 同样长
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    monkeypatch.setattr(tool, "_before_write", edit)
    manifest_before = (folder / ".manifest.json").read_bytes()
    plan = run(tmp_path, vault)
    assert plan["written"] == 0 and "跟算的时候不一样" in plan["items"][0]["write_failed"]
    assert not (folder / f"{STEM}.md").exists() and (folder / ".manifest.json").read_bytes() == manifest_before


def test_touched_file_is_not_written(tmp_path, monkeypatch):
    """内容没变、修改时间变了（比如刚同步过）：也不写，下次再跑。"""
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    monkeypatch.setattr(tool, "_before_write", lambda item: os.utime(folder / "transcripts" / f"{STEM}.md",
                                                                     ns=(1, 1_600_000_000_000_000_000)))
    plan = run(tmp_path, vault)
    assert plan["written"] == 0 and "跟算的时候不一样" in plan["items"][0]["write_failed"]
    assert not (folder / f"{STEM}.md").exists()


# ---------------------------------------------------------------- 命令行的保护

def test_backup_dir_must_be_outside_vault(tmp_path):
    vault = make_vault(tmp_path)
    with pytest.raises(ValueError, match="笔记库里面"):
        run(tmp_path, vault, backup_dir=str(vault / "备份"))
    with pytest.raises(ValueError, match="必须给"):
        run(tmp_path, vault, backup_dir="")
    rc = tool.main(["--root", str(vault), "--report", str(tmp_path / "rep"), "--apply",
                    "--backup-dir", str(vault / "Spark" / "备份"), "--locks-dir", str(tmp_path / "locks")])
    assert rc == 2
    assert (folder_of(vault) / "notes" / NOTE_NAME).exists() and not (vault / "Spark" / "备份").exists()


def test_apply_refused_when_server_listens(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    monkeypatch.setattr(tool, "server_running", lambda port=0: True)
    rc = tool.main(["--root", str(vault), "--report", str(tmp_path / "rep"), "--apply",
                    "--backup-dir", str(tmp_path / "backup"), "--locks-dir", str(tmp_path / "locks")])
    assert rc == 3
    assert (folder_of(vault) / "notes" / NOTE_NAME).exists() and not (folder_of(vault) / f"{STEM}.md").exists()


def test_main_dry_run_writes_reports_only(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    monkeypatch.setattr(tool, "server_running", lambda port=0: True)   # 只出报告时服务开着也行
    folder = folder_of(vault)
    snap = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    rc = tool.main(["--root", str(vault), "--report", str(tmp_path / "rep")])
    assert rc == 0
    assert {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()} == snap
    md = next((tmp_path / "rep").glob("*.md")).read_text(encoding="utf-8")
    js = json.loads(next((tmp_path / "rep").glob("*.json")).read_text(encoding="utf-8"))
    assert "| 要合成 | 1 |" in md and "| 其中三份齐 | 1 |" in md and "前后对比" in md
    assert js["counts"]["to_merge"] == 1 and js["items"][0]["new"] == f"{STEM}.md"
    assert not (folder / f"{STEM}.md").exists()


def test_main_apply_end_to_end(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    monkeypatch.setattr(tool, "server_running", lambda port=0: False)
    args = ["--root", str(vault), "--report", str(tmp_path / "rep"), "--apply",
            "--backup-dir", str(tmp_path / "backup"), "--locks-dir", str(tmp_path / "locks")]
    assert tool.main(args) == 0
    assert (folder_of(vault) / f"{STEM}.md").exists()
    assert not (vault / "Spark" / "剪藏" / ".migrate-times.lock").exists()   # 迁移锁放掉了
    assert tool.main(args) == 0


def test_lock_held_by_other_migration(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    monkeypatch.setattr(tool, "server_running", lambda port=0: False)
    (vault / "Spark" / "剪藏" / ".migrate-times.lock").write_text("1 x\n", encoding="utf-8")
    rc = tool.main(["--root", str(vault), "--report", str(tmp_path / "rep"), "--apply",
                    "--backup-dir", str(tmp_path / "backup"), "--locks-dir", str(tmp_path / "locks")])
    assert rc == 4
    assert (folder_of(vault) / "notes" / NOTE_NAME).exists()


def test_default_lock_dir_path(tmp_path):
    """真实库上不给 --locks-dir：处理记录锁走默认目录（测试里设置目录在临时目录）。"""
    vault = make_vault(tmp_path)
    plan = tool.run(str(vault), FOLDER, apply=True, backup_dir=str(tmp_path / "backup"))
    assert plan["written"] == 1
    assert core_manifest.load(str(folder_of(vault)))["entries"]["c8ba9982c4cd8b99"]["relative_path"] == f"{STEM}.md"


def test_main_without_locks_dir(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    monkeypatch.setattr(tool, "server_running", lambda port=0: False)
    rc = tool.main(["--root", str(vault), "--report", str(tmp_path / "rep"), "--apply",
                    "--backup-dir", str(tmp_path / "backup")])
    assert rc == 0 and (folder_of(vault) / f"{STEM}.md").exists()


def test_taken_backup_place_writes_nothing(tmp_path):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    taken = tmp_path / "backup" / FOLDER / "speech" / f"{STEM}.md"
    taken.parent.mkdir(parents=True)
    taken.write_text("别的", encoding="utf-8")
    manifest_before = (folder / ".manifest.json").read_bytes()
    plan = run(tmp_path, vault)
    assert plan["written"] == 0 and "备份位置已经有文件" in plan["items"][0]["write_failed"]
    assert not (folder / f"{STEM}.md").exists() and (folder / ".manifest.json").read_bytes() == manifest_before
    assert all((folder / rel).exists() for rel in plan["items"][0]["files"].values())


def test_orphan_files_give_exit_code_1(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    (folder_of(vault) / "speech" / "20260101_Only speech.md").write_text(SPEECH, encoding="utf-8")
    rc = tool.main(["--root", str(vault), "--report", str(tmp_path / "rep")])
    assert rc == 1
    js = json.loads(next((tmp_path / "rep").glob("*.json")).read_text(encoding="utf-8"))
    assert js["orphans"] == [{"file": "speech/20260101_Only speech.md", "reason": "配不齐：notes 和 transcripts 两份都要有"}]


# ---------------------------------------------------------------- 审查补的回归测试

def _main(vault, tmp_path, *extra, apply=True):
    args = ["--root", str(vault), "--report", str(tmp_path / "rep")]
    if apply:
        args += ["--apply", "--backup-dir", str(tmp_path / "backup"), "--locks-dir", str(tmp_path / "locks")]
    return tool.main(args + list(extra))


def _last_report(tmp_path):
    return json.loads(max((tmp_path / "rep").glob("*.json"), key=lambda q: q.stat().st_mtime_ns).read_text(encoding="utf-8"))


def test_crash_after_new_file_then_edit_needs_review(tmp_path, monkeypatch):
    """crash.py：写完新文件、改处理记录时崩了；用户又改了新文件。再跑不能当「已有新写法」跳过。"""
    vault = make_vault(tmp_path)
    folder = folder_of(vault)

    def boom(*a, **k):
        raise RuntimeError("simulated crash in manifest update")
    monkeypatch.setattr(core_manifest, "update", boom)
    assert _main(vault, tmp_path) == 1
    monkeypatch.undo()
    monkeypatch.setattr(tool, "server_running", lambda port=0: False)
    p = folder / f"{STEM}.md"
    assert p.exists()
    p.write_text(p.read_text(encoding="utf-8").replace("App launches", "==App launches=="), encoding="utf-8")
    assert _main(vault, tmp_path) == 1
    it = _last_report(tmp_path)["items"][0]
    assert it["status"] == tm.REVIEW and "写完新文件之后、改处理记录之前" in it["reason"]
    assert (folder / "notes" / NOTE_NAME).exists()
    assert core_manifest.load(str(folder))["entries"]["c8ba9982c4cd8b99"]["note_relative_path"]


def test_stop_after_row_update_then_edit_needs_review(tmp_path, monkeypatch):
    """crash2.py：改完处理记录、挪第一份之前停下；用户在新文件里加了读后感。"""
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    real = os.rename

    def stop(a, b):
        raise KeyboardInterrupt("simulated stop before first move")
    monkeypatch.setattr(tool.os, "rename", stop)
    with pytest.raises(KeyboardInterrupt):
        _main(vault, tmp_path)
    monkeypatch.setattr(tool.os, "rename", real)
    p = folder / f"{STEM}.md"
    p.write_text(p.read_text(encoding="utf-8").rstrip("\n") + "\n\n## 读后感\n\n用户加的一句。\n", encoding="utf-8")
    assert _main(vault, tmp_path) == 1
    it = _last_report(tmp_path)["items"][0]
    assert it["status"] == tm.REVIEW and "改完处理记录之后、挪旧文件之前" in it["reason"]
    assert (folder / "notes" / NOTE_NAME).exists() and "用户加的一句" in p.read_text(encoding="utf-8")


def test_skip_gives_exit_code_1(tmp_path):
    other = NEW_ARTICLE.replace("https://www.a16z.news/p/investing-in-boltz", URL)
    vault = make_vault(tmp_path, extra={"20260918_Other name.md": other})
    assert _main(vault, tmp_path) == 1
    assert _last_report(tmp_path)["items"][0]["status"] == tool.SKIP


def test_partial_move_is_finished_on_rerun(tmp_path, monkeypatch):
    """挪了一份就停下：再跑从备份认回 notes，把剩下的挪完。"""
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    real = os.rename
    n = {"c": 0}

    def once(a, b):
        n["c"] += 1
        if n["c"] == 2:
            raise KeyboardInterrupt("stop after first move")
        return real(a, b)
    monkeypatch.setattr(tool.os, "rename", once)
    with pytest.raises(KeyboardInterrupt):
        _main(vault, tmp_path)
    monkeypatch.setattr(tool.os, "rename", real)
    assert not (folder / "notes" / NOTE_NAME).exists() and (folder / "transcripts" / f"{STEM}.md").exists()
    assert _main(vault, tmp_path) == 0
    it = _last_report(tmp_path)["items"][0]
    assert it["status"] == tool.RESUME and it["written"]
    assert not any(list((folder / s).iterdir()) for s in ("notes", "transcripts", "speech"))
    back = tmp_path / "backup" / FOLDER
    assert (back / "speech" / f"{STEM}.md").read_text(encoding="utf-8") == SPEECH


def test_partial_move_with_edited_new_file_needs_review(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    real = os.rename
    n = {"c": 0}

    def once(a, b):
        n["c"] += 1
        if n["c"] == 2:
            raise KeyboardInterrupt("stop")
        return real(a, b)
    monkeypatch.setattr(tool.os, "rename", once)
    with pytest.raises(KeyboardInterrupt):
        _main(vault, tmp_path)
    monkeypatch.setattr(tool.os, "rename", real)
    p = folder / f"{STEM}.md"
    p.write_text(p.read_text(encoding="utf-8") + "\n改过\n", encoding="utf-8")
    assert _main(vault, tmp_path) == 1
    it = _last_report(tmp_path)["items"][0]
    assert it["status"] == tm.REVIEW and "挪了一部分旧文件之后" in it["reason"]
    assert (folder / "transcripts" / f"{STEM}.md").exists()


@pytest.mark.parametrize("speech", [True, False])
def test_verify_rejects_dropped_middle_group(speech):
    """dropv2.py：正文中间少了一组（原文连译文），核对要拦下。"""
    long_tr = TRANSCRIPT.replace("Subscribe now\n", "".join(f"Paragraph number {k} of the article body text.\n\n"
                                                             for k in range(9)) + "Subscribe now\n")
    long_sp = SPEECH.replace("Subscribe now\n", "".join(f"Paragraph number {k} of the article body text.\n\n"
                                                        f"> 正文第 {k} 段。\n\n" for k in range(9)) + "Subscribe now\n")
    res = merged(transcript=long_tr, speech=long_sp if speech else None)
    assert check(res) == []
    grp = "Paragraph number 4 of the article body text.\n\n" + ("> 正文第 4 段。\n\n" if speech else "")
    assert grp in res.text
    res.text = res.text.replace(grp, "", 1)
    bad = check(res)
    assert any("修剪规则算出" in b for b in bad) and any("正文中间" in b for b in bad)


def test_verify_rejects_drop_outside_trim_even_at_end():
    res = merged()
    res.text = res.text.replace("\n\nDownloads and retention, however, have barely moved at all since then.\n\n"
                                "> 然而下载量和留存率几乎没有变化。", "", 1)
    assert any("修剪规则算出" in b for b in check(res))


def test_transcript_paragraphs_must_be_in_speech():
    tr = TRANSCRIPT.replace("Subscribe now\n", "[00:01:02] Huberman: something only said on video.\n\nSubscribe now\n")
    with pytest.raises(tm.Review, match="整理稿和逐字记录不一致（transcripts 有 1/5 段不在 speech 里），等用户定"):
        merged(transcript=tr)
    note = NOTE.replace(URL, "https://www.youtube.com/watch?v=abc")
    with pytest.raises(tm.Review, match="^视频，整理稿和逐字记录不一致"):
        merged(note=note, transcript=tr)


def test_any_exception_per_item_is_caught_and_reported(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)

    def bad(path, text):
        raise RuntimeError("磁盘出怪事")
    monkeypatch.setattr(tool, "_write_new", bad)
    assert _main(vault, tmp_path) == 1
    it = _last_report(tmp_path)["items"][0]
    assert "RuntimeError: 磁盘出怪事" in it["write_failed"] and "没写新文件" in it["write_failed"]
    assert (folder_of(vault) / "notes" / NOTE_NAME).exists()
    assert "没写成" in max((tmp_path / "rep").glob("*.md"), key=lambda q: q.stat().st_mtime_ns).read_text(encoding="utf-8")


def test_before_note_is_printed(tmp_path, capsys):
    vault = make_vault(tmp_path)
    _main(vault, tmp_path, apply=False)
    out = capsys.readouterr().out
    assert "每台手机先同步一次，把发件箱清空" in out and "停掉 Spark 服务" in out and "关掉 Obsidian" in out


def test_waiting_cable_task_in_folder_blocks_apply(tmp_path):
    from core import paths
    vault = make_vault(tmp_path)
    p = os.path.join(paths.spark_home(), "cable-tasks.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tasks = {"t1": {"state": "waiting", "task": {"type": "save", "path": f"{FOLDER}/notes/{NOTE_NAME}"}},
             "t2": {"state": "done", "task": {"type": "save", "path": f"{FOLDER}/x.md"}}}
    with open(p, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False)
    try:
        assert _main(vault, tmp_path) == 5
        assert (folder_of(vault) / "notes" / NOTE_NAME).exists()
        tasks["t1"]["task"]["path"] = "Spark/剪藏/别的.md"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(tasks, f, ensure_ascii=False)
        assert _main(vault, tmp_path) == 0
    finally:
        os.remove(p)


def test_port_8760_checked_even_with_spark_port(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    monkeypatch.setenv("SPARK_PORT", "59999")
    assert tool.ports() == [8760, 59999]
    monkeypatch.setattr(tool, "server_running", lambda port=0: port == 8760)
    assert _main(vault, tmp_path) == 3
    monkeypatch.setattr(tool, "server_running", lambda port=0: port == 59999)
    assert _main(vault, tmp_path) == 3
    assert (folder_of(vault) / "notes" / NOTE_NAME).exists()


def test_port_checked_again_before_each_item(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    calls = {"n": 0}

    def flips(port=0):
        calls["n"] += 1
        return calls["n"] > 2      # main 查两个端口时没人；写这一篇前再查就有人了
    monkeypatch.setenv("SPARK_PORT", "59999")
    monkeypatch.setattr(tool, "server_running", flips)
    assert _main(vault, tmp_path) == 1
    it = _last_report(tmp_path)["items"][0]
    assert "端口有人在听" in it["write_failed"] and not (folder_of(vault) / f"{STEM}.md").exists()


def test_row_changed_during_apply_leaves_new_file_and_says_where(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)

    def edit_row(item):
        m = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
        m["entries"]["c8ba9982c4cd8b99"]["speech_relative_path"] = "speech/别的.md"
        (folder / ".manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(tool, "_before_write", edit_row)
    plan = run(tmp_path, vault)
    why = plan["items"][0]["write_failed"]
    assert "路径变了" in why and "处理记录没改" in why and f"新文件留在 {folder / (STEM + '.md')}" in why
    assert (folder / "notes" / NOTE_NAME).exists() and not (tmp_path / "backup" / FOLDER).exists()


def test_new_file_read_back_mismatch_stops(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    real = tool._write_new
    monkeypatch.setattr(tool, "_write_new", lambda path, text: real(path, text + "多一行\n"))
    manifest_before = (folder / ".manifest.json").read_bytes()
    plan = run(tmp_path, vault)
    assert "读回来跟算出来的不一样" in plan["items"][0]["write_failed"]
    assert (folder / ".manifest.json").read_bytes() == manifest_before and (folder / "notes" / NOTE_NAME).exists()


def test_backup_read_back_mismatch_is_reported(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    real = os.rename

    def corrupt(a, b):
        real(a, b)
        with open(b, "a", encoding="utf-8") as f:
            f.write("坏了")
    monkeypatch.setattr(tool.os, "rename", corrupt)
    plan = run(tmp_path, vault)
    monkeypatch.setattr(tool.os, "rename", real)
    assert "挪到备份后读回来不一样" in plan["items"][0]["write_failed"]


def test_file_touched_between_row_update_and_move(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    real = core_manifest.update

    def update_then_touch(*a, **k):
        out = real(*a, **k)
        os.utime(folder / "transcripts" / f"{STEM}.md", ns=(1, 1_600_000_000_000_000_000))
        return out
    monkeypatch.setattr(core_manifest, "update", update_then_touch)
    plan = run(tmp_path, vault)
    assert "挪之前" in plan["items"][0]["write_failed"]


def test_row_points_to_new_file_but_file_missing(tmp_path):
    row = _row("c8ba9982c4cd8b99")
    tool._new_row(row, f"{STEM}.md")
    vault = make_vault(tmp_path, rows={"c8ba9982c4cd8b99": row})
    plan = run(tmp_path, vault)
    it = plan["items"][0]
    assert it["status"] == tm.REVIEW and "可新文件不在" in it["reason"] and plan["written"] == 0


OVERVIEW = f"""# a16z

- [{TITLE}](<notes/{NOTE_NAME}>) · [文字记录](<transcripts/{STEM}.md>) · [整理稿](<speech/{STEM}.md>)
- [不见了的](<notes/20250101 Gone.md>)
- [Boltz](<20261118_Investing in Boltz.md>)
"""


def test_overview_and_summary_links_are_rewritten(tmp_path):
    vault = make_vault(tmp_path, extra={"a16z.md": OVERVIEW})
    folder = folder_of(vault)
    m = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    m["overall_summary"] = f"### 主题索引\n- [{TITLE}](<notes/{NOTE_NAME}>)\n"
    (folder / ".manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    dry = run(tmp_path, vault, apply=False)
    assert dry["links"] == {"overview": 3, "summary": 1, "briefs": 0, "unmapped": ["notes/20250101 Gone.md"]}
    plan = run(tmp_path, vault)
    assert plan["links"]["overview"] == 3 and plan["links"]["summary"] == 1
    assert plan["links"]["unmapped"] == ["notes/20250101 Gone.md"]
    ov = (folder / "a16z.md").read_text(encoding="utf-8")
    assert f"(<{STEM}.md>) · [文字记录](<{STEM}.md>) · [整理稿](<{STEM}.md>)" in ov
    assert "(<notes/20250101 Gone.md>)" in ov and "(<20261118_Investing in Boltz.md>)" in ov
    assert core_manifest.load(str(folder))["overall_summary"] == f"### 主题索引\n- [{TITLE}](<{STEM}.md>)\n"
    again = run(tmp_path, vault, backup_dir=str(tmp_path / "b2"))
    assert again["links"]["overview"] == 0 and again["links"]["summary"] == 0


def test_links_left_by_earlier_run_are_still_mapped(tmp_path):
    """上次转完、没换链接就停了：旧文件不在、新文件在、处理记录指向它，照文件名对上。"""
    vault = make_vault(tmp_path)
    run(tmp_path, vault)
    folder = folder_of(vault)
    (folder / "a16z.md").write_text(OVERVIEW, encoding="utf-8")
    plan = run(tmp_path, vault, backup_dir=str(tmp_path / "b2"))
    assert plan["links"]["overview"] == 3


def test_verify_catches_lost_star_and_later():
    note = NOTE.replace('链接: "', 'starred: true\nlater: "2026-10-01"\n链接: "', 1)
    res = merged(note=note)
    assert check(res) == []
    full = res.text
    res.text = full.replace("starred: true\n", "", 1)
    assert any("星标" in b for b in check(res))
    res.text = full.replace('later: "2026-10-01"\n', "", 1)
    assert any("稍后再读" in b for b in check(res))


def test_verify_catches_wrong_url_and_format():
    res = merged()
    full = res.text
    res.text = full.replace(f'url: "{URL}"', 'url: "https://example.com/x"', 1)
    assert any("网址" in b for b in check(res))
    res.text = full.split("\n---\n", 1)[1]
    assert any("不是剪藏写法" in b for b in check(res))


def test_backup_on_other_disk_is_refused(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    back = tmp_path / "backup"
    back.mkdir()
    real = os.stat

    def fake(p, *a, **k):
        st = real(p, *a, **k)
        if os.path.realpath(p) == os.path.realpath(back):
            class Other:
                st_dev = st.st_dev + 1

                def __getattr__(self, k):
                    return getattr(st, k)
            return Other()
        return st
    monkeypatch.setattr(tool.os, "stat", fake)
    with pytest.raises(ValueError, match="同一个磁盘"):
        tool.check_backup_dir(str(vault), str(back))


def test_stale_tmp_files_are_cleaned_on_apply(tmp_path):
    vault = make_vault(tmp_path)
    tmp = folder_of(vault) / f"{STEM}.md.{'a' * 32}.tmp"
    tmp.write_text("半截", encoding="utf-8")
    os.utime(tmp, (1, 1))
    assert _main(vault, tmp_path) == 0
    assert not tmp.exists()


def test_row_with_new_path_but_old_keys_needs_review(tmp_path):
    row = dict(_row("c8ba9982c4cd8b99"), relative_path=f"{STEM}.md")
    vault = make_vault(tmp_path, rows={"c8ba9982c4cd8b99": row})
    plan = run(tmp_path, vault)
    assert plan["items"][0]["status"] == tm.REVIEW and "对不上" in plan["items"][0]["reason"]


def test_dot_files_and_symlinks(tmp_path):
    vault = make_vault(tmp_path)
    folder = folder_of(vault)
    (folder / "notes" / ".hidden.md").write_text("x", encoding="utf-8")
    plan = run(tmp_path, vault, apply=False)
    assert plan["orphans"] == []
    vault2 = make_vault(tmp_path / "two")
    f2 = folder_of(vault2)
    real = f2 / "speech" / f"{STEM}.md"
    (tmp_path / "elsewhere.md").write_text(SPEECH, encoding="utf-8")
    real.unlink()
    real.symlink_to(tmp_path / "elsewhere.md")
    plan = run(tmp_path, vault2, apply=False)
    assert plan["items"][0]["status"] == tm.REVIEW and "符号链接" in plan["items"][0]["reason"]


def _move_notes_to_backup(tmp_path, vault):
    back = tmp_path / "backup" / FOLDER / "notes"
    back.mkdir(parents=True, exist_ok=True)
    os.rename(folder_of(vault) / "notes" / NOTE_NAME, back / NOTE_NAME)


def test_partial_with_old_row_needs_review(tmp_path):
    vault = make_vault(tmp_path)
    text = run(tmp_path, vault, apply=False)["items"][0]["result"].text
    (folder_of(vault) / f"{STEM}.md").write_text(text, encoding="utf-8")
    _move_notes_to_backup(tmp_path, vault)
    plan = run(tmp_path, vault)
    it = plan["items"][0]
    assert it["status"] == tm.REVIEW and "处理记录还没指向新文件" in it["reason"]
    assert (folder_of(vault) / "transcripts" / f"{STEM}.md").exists()


def test_partial_without_new_file_needs_review(tmp_path):
    vault = make_vault(tmp_path)
    _move_notes_to_backup(tmp_path, vault)
    plan = run(tmp_path, vault)
    it = plan["items"][0]
    assert it["status"] == tm.REVIEW and "新文件" in it["reason"] and "不在" in it["reason"]
    assert run(tmp_path, vault, apply=False, backup_dir=None)["orphans"]   # 不给备份目录就认不回来：记配不上


# ---------------------------------------------------------------- 第二轮审查补的回归测试

def add_triple(vault, title, date="20260919", url=URL, rid="d1d1d1d1d1d1d1d1"):
    """再加一份旧三份：标题、文件名、链接可以换。返回 (notes 的名字, 文件名主干)。"""
    stem, note_name = f"{date}_{title}", f"{date} {title}.md"
    sw = lambda t: t.replace(TITLE, title).replace(STEM, stem).replace(NOTE_NAME[:-3], note_name[:-3]).replace(URL, url)  # noqa: E731
    folder = folder_of(vault)
    (folder / "notes" / note_name).write_text(sw(NOTE), encoding="utf-8")
    (folder / "transcripts" / f"{stem}.md").write_text(sw(TRANSCRIPT), encoding="utf-8")
    (folder / "speech" / f"{stem}.md").write_text(sw(SPEECH), encoding="utf-8")
    m = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    row = _row(rid)
    row["entry"].update(title=title, url=url)
    row.update(relative_path=f"transcripts/{stem}.md", speech_relative_path=f"speech/{stem}.md",
               note_relative_path=f"notes/{note_name}")
    m["entries"][rid] = row
    (folder / ".manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    return note_name, stem


# 1 备份目录大小写

def test_backup_dir_inside_vault_with_other_case_is_refused(tmp_path):
    vault = make_vault(tmp_path)
    bad = str(vault).upper() + "/bak"
    with pytest.raises(ValueError, match="笔记库里面"):
        tool.check_backup_dir(str(vault), bad)
    with pytest.raises(ValueError, match="笔记库里面"):
        tool.check_backup_dir(str(vault), str(vault).swapcase())
    assert not (vault / "bak").exists()


def test_backup_dir_unicode_form_is_folded(tmp_path):
    import unicodedata
    v = tmp_path / "Café库"
    (v / "Spark").mkdir(parents=True)
    nfd = unicodedata.normalize("NFD", str(v)) + "/bak"
    with pytest.raises(ValueError, match="笔记库里面"):
        tool.check_backup_dir(str(v), nfd)


def test_backup_dir_same_inode_through_other_case_is_refused(tmp_path):
    vault = make_vault(tmp_path)
    other = str(tmp_path).swapcase() + "/vault/bak/deeper"
    if not os.path.isdir(os.path.dirname(os.path.dirname(other))):
        pytest.skip("磁盘分大小写，没有同一个目录的另一种写法")
    with pytest.raises(ValueError, match="笔记库里面"):
        tool.check_backup_dir(str(vault), other)
    assert not (vault / "bak").exists()


def test_walks_into_compares_inodes(tmp_path):
    vault = make_vault(tmp_path)
    assert tool._walks_into(str(vault / "not" / "there"), str(vault))
    assert not tool._walks_into(str(tmp_path / "elsewhere" / "x"), str(vault))


# 2 括号标题的链接

def test_links_with_parentheses_in_title_are_replaced_or_counted(tmp_path):
    vault = make_vault(tmp_path)
    note_name, stem = add_triple(vault, "Title (Part 1)", url="https://example.com/p1")
    link = f"[x](<notes/{note_name}>) [t](<transcripts/{stem}.md>)"
    gone = "[g](<notes/20250101 Gone (Part 2).md>)"
    folder = folder_of(vault)
    (folder / "a16z.md").write_text(f"# a16z\n\n- {link}\n- {gone}\n", encoding="utf-8")
    m = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    m["overall_summary"] = f"- {link}\n"
    (folder / ".manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    plan = run(tmp_path, vault)
    assert plan["written"] == 2
    ov = (folder / "a16z.md").read_text(encoding="utf-8")
    assert f"[x](<{stem}.md>) [t](<{stem}.md>)" in ov
    assert core_manifest.load(str(folder))["overall_summary"] == f"- [x](<{stem}.md>) [t](<{stem}.md>)\n"
    assert plan["links"]["unmapped"] == ["notes/20250101 Gone (Part 2).md"]


def test_unmapped_paren_link_gives_exit_1(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    (folder_of(vault) / "a16z.md").write_text("# a16z\n\n[g](<notes/20250101 Gone (Part 2).md>)\n", encoding="utf-8")
    assert _main(vault, tmp_path) == 1
    assert _last_report(tmp_path)["counts"]["links_unmapped"] == 1


def test_unrecognized_link_form_still_counts_as_unmapped(tmp_path):
    vault = make_vault(tmp_path)
    (folder_of(vault) / "a16z.md").write_text("# a16z\n\n[g](<notes/x.md#part>) [h](transcripts/y.txt)\n", encoding="utf-8")
    plan = run(tmp_path, vault)
    assert plan["links"]["unmapped"] == ["notes/x.md#part", "transcripts/y.txt"]


# 3 同一个链接

def test_same_link_twice_in_one_run_converts_only_first(tmp_path):
    vault = make_vault(tmp_path)
    note_name, stem = add_triple(vault, "Second Copy")
    plan = run(tmp_path, vault)
    by = {i["new"]: i for i in plan["items"]}
    assert by[f"{STEM}.md"]["status"] == tool.CONVERT and by[f"{STEM}.md"].get("written")
    second = by[f"{stem}.md"]
    assert second["status"] == tm.REVIEW and f"{STEM}.md" in second["reason"]
    assert not (folder_of(vault) / f"{stem}.md").exists() and (folder_of(vault) / "notes" / note_name).exists()
    articles = [p for p in folder_of(vault).glob("*.md") if URL in p.read_text(encoding="utf-8")]
    assert len(articles) == 1


# 4 接着做也设修改时间

def test_resume_sets_mtime_of_new_file_to_notes_mtime(tmp_path):
    vault = make_vault(tmp_path)
    plan = run(tmp_path, vault, apply=False)
    new = folder_of(vault) / f"{STEM}.md"
    new.write_text(plan["items"][0]["result"].text, encoding="utf-8")
    assert new.stat().st_mtime_ns != 1_700_000_000_000_000_000
    plan = run(tmp_path, vault)
    assert plan["items"][0]["status"] == tool.RESUME and plan["written"] == 1
    assert new.stat().st_mtime_ns == 1_700_000_000_000_000_000


def test_resume_after_notes_moved_uses_backup_notes_mtime(tmp_path):
    vault = make_vault(tmp_path)
    plan = run(tmp_path, vault, apply=False)
    folder = folder_of(vault)
    new = folder / f"{STEM}.md"
    new.write_text(plan["items"][0]["result"].text, encoding="utf-8")
    m = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    tool._new_row(m["entries"]["c8ba9982c4cd8b99"], f"{STEM}.md")
    (folder / ".manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    _move_notes_to_backup(tmp_path, vault)
    plan = run(tmp_path, vault)
    assert plan["written"] == 1
    assert new.stat().st_mtime_ns == 1_700_000_000_000_000_000


# 6 迁移锁

def _args(vault, tmp_path):
    return ["--root", str(vault), "--report", str(tmp_path / "rep"), "--apply",
            "--backup-dir", str(tmp_path / "backup"), "--locks-dir", str(tmp_path / "locks")]


def test_lock_is_touched_after_each_article(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    add_triple(vault, "Second Copy", url="https://example.com/second")
    lock = vault / "Spark" / "剪藏" / ".migrate-times.lock"
    old = 1_000_000_000
    seen = []
    orig = tool._before_write

    def age(item):
        seen.append(lock.stat().st_mtime)      # 这一篇开始前的锁时间
        os.utime(lock, (old, old))             # 假装这一篇做了很久
    monkeypatch.setattr(tool, "_before_write", age)
    monkeypatch.setattr(tool, "apply_links", lambda *a, **k: seen.append(lock.stat().st_mtime) or
                        {"overview": 0, "summary": 0, "briefs": 0, "unmapped": []})
    assert tool.main(_args(vault, tmp_path)) == 0
    monkeypatch.setattr(tool, "_before_write", orig)
    assert len(seen) == 3
    assert seen[1] > old + 1000 and seen[2] > old + 1000      # 第一篇之后、换链接之前，锁都被碰过


def test_lock_is_not_deleted_when_another_process_owns_it(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    lock = vault / "Spark" / "剪藏" / ".migrate-times.lock"

    def steal(item):
        lock.write_text("999999 2026-12-05T00:00:00\n", encoding="utf-8")   # 锁过期，别人接手了
    monkeypatch.setattr(tool, "_before_write", steal)
    assert tool.main(_args(vault, tmp_path)) == 0
    assert lock.read_text(encoding="utf-8").startswith("999999")


def test_release_lock_only_deletes_own(tmp_path):
    p = tmp_path / "l"
    p.write_text(f"{os.getpid()} x\n", encoding="utf-8")
    assert tool.release_lock(str(p)) and not p.exists()
    p.write_text("1 x\n", encoding="utf-8")
    assert not tool.release_lock(str(p)) and p.exists()
    assert not tool.release_lock(str(tmp_path / "none"))


# 7 简报里的链接

def _brief_text(prefix, *rels):
    return "# 信息简报：x\n\n" + "\n".join(f"{i}. [\\[{i}\\]](<{prefix}{r}>)" for i, r in enumerate(rels, 1)) + "\n"


@pytest.mark.parametrize("new_layout", [True, False])
def test_briefing_links_to_converted_articles_are_replaced(tmp_path, new_layout):
    vault = make_vault(tmp_path)
    note_name, stem = add_triple(vault, "Title (Part 1)", url="https://example.com/p1")
    spark = vault / "Spark"
    if new_layout:
        bdir, prefix = spark / "报告" / "简报", "../../信息/a16z/"
        bdir.mkdir(parents=True, exist_ok=True)
        (spark / "报告" / ".layout").write_text("1\n", encoding="utf-8")
    else:
        bdir, prefix = spark / "信息" / "简报", "../a16z/"
    bdir.mkdir(parents=True, exist_ok=True)
    other = "../../信息/Other/notes/20260101 Keep.md" if new_layout else "../Other/notes/20260101 Keep.md"
    f = bdir / "20261001 信息简报：x.md"
    f.write_text(_brief_text(prefix, f"notes/{NOTE_NAME}", f"transcripts/{stem}.md", "notes/20250101 Gone.md")
                 + f"[o](<{other}>)\n", encoding="utf-8")
    os.utime(f, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    plan = run(tmp_path, vault)
    text = f.read_text(encoding="utf-8")
    assert f"(<{prefix}{STEM}.md>)" in text and f"(<{prefix}{stem}.md>)" in text
    assert "20250101 Gone.md" in text and f"(<{other}>)" in text          # 没对照的、别的订阅的不动
    assert plan["links"]["briefs"] == 2
    assert plan["links"]["unmapped"] == [f"{f.name}：notes/20250101 Gone.md"]
    assert f.stat().st_mtime_ns == 1_600_000_000_000_000_000
    assert tool.main(_args(vault, tmp_path)) == 1                         # 换不了的链接：退出码 1
    assert run(tmp_path, vault, backup_dir=str(tmp_path / "b2"))["links"]["briefs"] == 0


def test_briefing_links_from_earlier_run_are_mapped(tmp_path):
    vault = make_vault(tmp_path)
    run(tmp_path, vault)
    bdir = vault / "Spark" / "报告" / "简报"
    bdir.mkdir(parents=True)
    (vault / "Spark" / "报告" / ".layout").write_text("1\n", encoding="utf-8")
    (bdir / "b.md").write_text(_brief_text("../../信息/a16z/", f"notes/{NOTE_NAME}"), encoding="utf-8")
    plan = run(tmp_path, vault, backup_dir=str(tmp_path / "b2"))
    assert plan["links"]["briefs"] == 1 and plan["links"]["unmapped"] == []
    assert f"<../../信息/a16z/{STEM}.md>" in (bdir / "b.md").read_text(encoding="utf-8")


def test_briefing_changed_during_replace_is_not_written(tmp_path, monkeypatch):
    vault = make_vault(tmp_path)
    bdir = vault / "Spark" / "报告" / "简报"
    bdir.mkdir(parents=True)
    (vault / "Spark" / "报告" / ".layout").write_text("1\n", encoding="utf-8")
    f = bdir / "b.md"
    text = _brief_text("../../信息/a16z/", f"notes/{NOTE_NAME}")
    f.write_text(text, encoding="utf-8")
    real = tool.rewrite_brief

    def sneaky(t, brief, folder, mapping):
        out = real(t, brief, folder, mapping)
        f.write_text(text + "手改\n", encoding="utf-8")                   # 算完、写前被人改了
        return out
    monkeypatch.setattr(tool, "rewrite_brief", sneaky)
    plan = run(tmp_path, vault)
    assert "手改" in f.read_text(encoding="utf-8") and f"notes/{NOTE_NAME}" in f.read_text(encoding="utf-8")
    assert "被改了" in plan["links"]["error"]


def test_remark_with_same_id_in_other_folder_is_not_carried(tmp_path, monkeypatch):
    """同编号的一期在另一个文件夹里有备注：这一篇不拿，也不清掉那条记录（审核 B1）。"""
    from core import remarks
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "settings" / "settings.json"))
    vault = make_vault(tmp_path)
    other = vault / "Spark" / "信息" / "别的订阅"
    other.mkdir(parents=True)
    remarks.update_side(lambda d: d["items"].update({"c8ba9982c4cd8b99": {"folder": "信息/别的订阅", "note": "别人的备注", "at": 1}}),
                        str(vault))
    run(tmp_path, vault)
    assert remarks.read_side(str(vault))["items"]["c8ba9982c4cd8b99"]["note"] == "别人的备注"
    assert not any("别人的备注" in p.read_text(encoding="utf-8") for p in folder_of(vault).glob("*.md"))
