"""处理记录（.manifest.json）里条目行的定格测试：五处写条目行的代码，各喂一份固定输入，
写出来的 JSON 文本（字段、取值、字段顺序）要和这里存的一字不差。

重构处理记录的读写和建行（core/manifest.py）时用它兜底：行为没变，这些期望值一个字都不用改。
要改期望值，说明写进笔记库的格式变了，得同时改 docs/处理记录格式.md 和手机端。
"""

import json
import os
import re
from unittest import mock

from apps.summit2md import pipeline, tracking
from core import sources

LLM = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}
SUMMARY = {"tldr": "一句", "body": "- 点"}


def _text(data) -> str:
    """带缩进的 JSON 文本，字段顺序照原样；updated_at 是写的那一刻，换成固定的字。"""
    text = json.dumps(data, ensure_ascii=False, indent=2)
    return re.sub(r'"updated_at": "[^"]+"', '"updated_at": "T"', text)


def _disk(folder) -> str:
    with open(os.path.join(str(folder), ".manifest.json"), encoding="utf-8") as f:
        return _text(json.load(f))


def _same(got: str, expected: str) -> None:
    assert got == expected.strip("\n"), got


# ---------------------------------------------------------------- 手机存的信息文章（tracking.save_item）

SAVE_ITEM = """
{
  "entries": {
    "a1": {
      "rank": 1,
      "entry": {
        "id": "a1",
        "title": "文章一",
        "url": "https://x.test/a1",
        "duration": 0,
        "is_raw_session": false,
        "source_type": "rss",
        "publish_date": "20261101",
        "publish_at": "2026-11-01T08:00:00+00:00",
        "captured_at": "2026-11-02T09:00:00+00:00",
        "categories": [
          "研究"
        ]
      },
      "ok": true,
      "error": null,
      "relative_path": "20261101_文章一.md",
      "speech_relative_path": null,
      "summary": {
        "tldr": "一句",
        "body": "- 点"
      },
      "truncated": false,
      "updated_at": "T"
    }
  }
}
"""


def test_save_item_row(tmp_path):
    folder = str(tmp_path / "信息跟进" / "甲")
    entry = {"id": "a1", "title": "文章一", "url": "https://x.test/a1", "source_type": "rss",
             "publish_date": "20261101", "publish_at": "2026-11-01T08:00:00+00:00",
             "captured_at": "2026-11-02T09:00:00+00:00", "categories": ["研究"]}
    tracking.save_item(folder, entry, dict(SUMMARY), "20261101_文章一.md", "# 文章一\n")
    _same(_disk(folder), SAVE_ITEM)


# ---------------------------------------------------------------- 删掉的信息文章（core/feed_ledger.mark_deleted 改上面那一行）

DELETED_ITEM = SAVE_ITEM.replace('''      "ok": true,
      "error": null,
      "relative_path": "20261101_文章一.md",''', '''      "ok": false,
      "error": "删掉了（移进了废纸篓），不再列进新内容",
      "relative_path": null,''').replace('''      "updated_at": "T"
    }''', '''      "updated_at": "T",
      "no_content": true,
      "deleted": true,
      "deleted_path": "20261101_文章一.md"
    }''')


def test_mark_deleted_row(tmp_path):
    from core import feed_ledger
    folder = str(tmp_path / "信息跟进" / "甲")
    entry = {"id": "a1", "title": "文章一", "url": "https://x.test/a1", "source_type": "rss",
             "publish_date": "20261101", "publish_at": "2026-11-01T08:00:00+00:00",
             "captured_at": "2026-11-02T09:00:00+00:00", "categories": ["研究"]}
    tracking.save_item(folder, entry, dict(SUMMARY), "20261101_文章一.md", "# 文章一\n")
    assert feed_ledger.mark_deleted(folder, "20261101_文章一.md")
    assert DELETED_ITEM != SAVE_ITEM
    _same(_disk(folder), DELETED_ITEM)


# ---------------------------------------------------------------- 手机存的一期节目（tracking.save_episode）

SAVE_EPISODE = """
{
  "entries": {
    "v9": {
      "rank": 1,
      "entry": {
        "id": "v9",
        "title": "第九期",
        "url": "https://www.youtube.com/watch?v=v9",
        "duration": 1800,
        "publish_date": "20261103",
        "publish_at": "2026-11-03T08:00:00+00:00",
        "captured_at": "2026-11-04T09:00:00+00:00"
      },
      "ok": true,
      "error": null,
      "relative_path": "transcripts/20261103_第九期.md",
      "speech_relative_path": null,
      "speech_en_relative_path": null,
      "summary": {
        "tldr": "一句",
        "body": "- 点"
      },
      "truncated": false,
      "updated_at": "T",
      "note_relative_path": "notes/20261103 第九期.md"
    }
  },
  "content_type": "series"
}
"""


def test_save_episode_row(tmp_path):
    folder = str(tmp_path / "节目")
    entry = {"id": "v9", "title": "第九期", "url": "https://www.youtube.com/watch?v=v9", "duration": 1800,
             "publish_date": "20261103", "publish_at": "2026-11-03T08:00:00+00:00",
             "captured_at": "2026-11-04T09:00:00+00:00"}
    tracking.save_episode(folder, entry, dict(SUMMARY), [(0.0, "Hello."), (5.0, "World.")], "en")
    _same(_disk(folder), SAVE_EPISODE)


# ---------------------------------------------------------------- 信息跟进处理一条（tracking.process_item）

PROCESS_ITEM = """
{
  "entries": {
    "b1": {
      "rank": 1,
      "entry": {
        "id": "b1",
        "title": "Post one",
        "url": "https://y.test/b1",
        "duration": 0,
        "is_raw_session": false,
        "source_type": "rss",
        "publish_date": "20261104",
        "publish_at": "2026-11-04T08:00:00+00:00",
        "captured_at": "2026-11-05T09:00:00+00:00",
        "body_url": "https://y.test/b1/full"
      },
      "ok": true,
      "error": null,
      "relative_path": "20261104_Post one.md",
      "speech_relative_path": null,
      "summary": {
        "tldr": "一句",
        "body": "- 点"
      },
      "truncated": false,
      "updated_at": "T"
    },
    "b2": {
      "rank": 2,
      "entry": {
        "id": "b2",
        "title": "Post two",
        "url": "https://y.test/b2",
        "duration": 0,
        "is_raw_session": false,
        "source_type": "rss",
        "publish_date": "20261105",
        "captured_at": "2026-11-06T09:00:00+00:00"
      },
      "ok": false,
      "error": "被拦了",
      "relative_path": null,
      "speech_relative_path": null,
      "summary": null,
      "truncated": false,
      "updated_at": "T",
      "blocked_count": 1
    }
  }
}
"""


def test_process_item_rows_ok_and_blocked(tmp_path):
    sub = {"id": "s", "name": "乙", "folder": str(tmp_path / "信息跟进" / "乙"), "source_type": "rss", "category": "c"}
    ok = {"id": "b1", "title": "Post one", "url": "https://y.test/b1", "source_type": "rss",
          "publish_date": "20261104", "publish_at": "2026-11-04T08:00:00+00:00",
          "captured_at": "2026-11-05T09:00:00+00:00", "body_url": "https://y.test/b1/full"}
    blocked = {"id": "b2", "title": "Post two", "url": "https://y.test/b2", "source_type": "rss",
               "publish_date": "20261105", "captured_at": "2026-11-06T09:00:00+00:00"}
    with mock.patch.object(tracking, "_fetch_paragraphs", return_value=["第一段正文。" * 20, "第二段正文。" * 20]), \
         mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 一句\n- 点"):
        assert tracking.process_item(sub, ok, llm=LLM, summary_length="medium", max_chars=20000)["ok"]
    with mock.patch.object(tracking, "_fetch_paragraphs", side_effect=sources.FetchBlocked("被拦了")):
        assert not tracking.process_item(sub, blocked, llm=LLM, summary_length="medium", max_chars=20000)["ok"]
    _same(_disk(sub["folder"]), PROCESS_ITEM)


# ---------------------------------------------------------------- 会议 / 节目流水线

def _conf(root, title="Conf"):
    """一个已经有文字记录和整理稿的会议文件夹；返回 (文件夹, 这次要处理的条目, 记录里存着的条目, 两个文件的相对路径)。"""
    out_dir = os.path.join(str(root), title)
    os.makedirs(os.path.join(out_dir, "transcripts"))
    os.makedirs(os.path.join(out_dir, "speech"))
    entry = {"id": "v1", "title": "Talk", "url": "https://www.youtube.com/watch?v=v1", "duration": 60,
             "index": 1, "is_raw_session": False}
    saved = dict(entry, publish_date="20261014", publish_at="2026-10-14T09:00:00+00:00",
                 captured_at="2026-10-15T09:00:00+00:00")
    summary = {"tldr": "", "body": "_（摘要生成失败：temporary error）_"}
    t_rel, s_rel = "transcripts/001_Talk.md", "speech/001_Talk.md"
    with open(os.path.join(out_dir, t_rel), "w", encoding="utf-8") as f:
        f.write(pipeline.render_transcript_md(saved, title, [(0, "Hello.")], summary, "en",
                                              include_summary=False, speech_relative_path=s_rel))
    with open(os.path.join(out_dir, s_rel), "w", encoding="utf-8") as f:
        f.write(pipeline.render_speech_md(saved, title, "BODY", None, None, summary=summary,
                                          transcript_relative_path=t_rel, speech_lang_mode="original"))
    return out_dir, entry, saved, summary, t_rel, s_rel


BOOTSTRAP = """
{
  "entries": {
    "7565a909ab0d99b9": {
      "rank": 1,
      "entry": {
        "id": "7565a909ab0d99b9",
        "title": "Talk",
        "url": "https://www.youtube.com/watch?v=v1",
        "duration": 60,
        "is_raw_session": false
      },
      "ok": true,
      "error": null,
      "relative_path": "transcripts/001_Talk.md",
      "speech_relative_path": "speech/001_Talk.md",
      "summary": {
        "tldr": "",
        "body": "_（摘要生成失败：temporary error）_"
      },
      "updated_at": "T"
    }
  }
}
"""


def test_bootstrap_from_disk_row(tmp_path):
    """没有处理记录的旧文件夹：从磁盘上的文件补登记。"""
    out_dir, *_ = _conf(tmp_path)
    manifest = {"entries": {}}
    assert pipeline._bootstrap_manifest_from_disk(out_dir, manifest) is True
    _same(_text(manifest), BOOTSTRAP)


FINALIZE = """
{
  "content_type": "summit",
  "entries": {
    "v1": {
      "rank": 1,
      "entry": {
        "id": "v1",
        "title": "Talk",
        "url": "https://www.youtube.com/watch?v=v1",
        "duration": 60,
        "is_raw_session": false,
        "source_type": null,
        "publish_date": "20261014",
        "publish_at": "2026-10-14T09:00:00+00:00",
        "captured_at": "2026-10-15T09:00:00+00:00",
        "session_type": "talk",
        "session_type_override": null,
        "agenda_meta": null,
        "sub_kind": null
      },
      "ok": true,
      "error": null,
      "relative_path": "transcripts/001_Talk.md",
      "speech_relative_path": "speech/001_Talk.md",
      "speech_en_relative_path": null,
      "speech_lang_mode": null,
      "summary": {
        "tldr": "ok",
        "body": "- point"
      },
      "truncated": false,
      "updated_at": "T"
    }
  },
  "source_url": "https://www.youtube.com/playlist?list=test"
}
"""


def test_process_job_finalize_row(tmp_path):
    """流水线跑完一条写的行（这里走「只补小结」那条路，不联网）。"""
    out_dir, entry, saved, summary, t_rel, s_rel = _conf(tmp_path)
    manifest = {"content_type": "summit", "entries": {"v1": {
        "rank": 1, "entry": saved, "ok": True, "error": None,
        "relative_path": t_rel, "speech_relative_path": s_rel, "summary": summary}}}
    with open(os.path.join(out_dir, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    with mock.patch.object(pipeline, "summarize", return_value="TLDR: ok\n- point"):
        pipeline.process_job(summit_title="Conf", source_url="https://www.youtube.com/playlist?list=test",
                             entries=[entry], output_base_dir=str(tmp_path), backend="cli", api_key="", model="",
                             lang_prefs=["en"], do_summary=True, do_overall_summary=False)
    _same(_disk(out_dir), FINALIZE)
