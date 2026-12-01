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
    # 文字来源的正文走 _fetch_article（剪藏写法的 Markdown）；处理记录的行跟以前一字不差
    with mock.patch.object(tracking, "_fetch_article",
                           return_value={"markdown": "第一段正文。" * 20 + "\n\n" + "第二段正文。" * 20, "images": {}}), \
         mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 一句\n- 点"):
        assert tracking.process_item(sub, ok, llm=LLM, summary_length="medium", max_chars=20000)["ok"]
    with mock.patch.object(tracking, "_fetch_article", side_effect=sources.FetchBlocked("被拦了")):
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


# ---------------------------------------------------------------- 补充：流水线写的行（finalize_row）的其它路径

FINALIZE_FAILED = """
{
  "entries": {
    "f1": {
      "rank": 1,
      "entry": {
        "id": "f1",
        "title": "Bad",
        "url": "https://www.youtube.com/watch?v=f1",
        "duration": 30,
        "is_raw_session": false,
        "source_type": null,
        "publish_date": null,
        "session_type": "talk",
        "session_type_override": null,
        "agenda_meta": null,
        "sub_kind": null
      },
      "ok": false,
      "error": "未能下载到字幕（该视频可能未生成字幕，或网络出错）",
      "relative_path": null,
      "speech_relative_path": null,
      "speech_en_relative_path": null,
      "speech_lang_mode": null,
      "summary": null,
      "truncated": false,
      "updated_at": "T"
    }
  },
  "content_type": "summit",
  "source_url": "https://www.youtube.com/playlist?list=test"
}
"""


def test_process_job_finalize_failed_row(tmp_path):
    """处理失败的一条：ok 为假、带 error，路径都是空。"""
    entry = {"id": "f1", "title": "Bad", "url": "https://www.youtube.com/watch?v=f1", "duration": 30,
             "is_raw_session": False}
    with mock.patch.object(pipeline, "download_subtitle", return_value=None):
        pipeline.process_job(summit_title="Conf", source_url="https://www.youtube.com/playlist?list=test",
                             entries=[entry], output_base_dir=str(tmp_path), backend="cli", api_key="", model="",
                             lang_prefs=["en"], do_summary=False, do_overall_summary=False)
    _same(_disk(tmp_path / "Conf"), FINALIZE_FAILED)


FINALIZE_NOTE = """
{
  "content_type": "summit",
  "entries": {
    "n1": {
      "rank": 4,
      "entry": {
        "id": "n1",
        "title": "Again",
        "url": "https://www.youtube.com/watch?v=n1",
        "duration": 30,
        "is_raw_session": false,
        "source_type": null,
        "publish_date": null,
        "session_type": "talk",
        "session_type_override": null,
        "agenda_meta": null,
        "sub_kind": null
      },
      "ok": false,
      "error": "未能下载到字幕（该视频可能未生成字幕，或网络出错）",
      "relative_path": null,
      "speech_relative_path": null,
      "speech_en_relative_path": null,
      "speech_lang_mode": null,
      "summary": null,
      "truncated": false,
      "updated_at": "T",
      "note_relative_path": "notes/Again 改过名.md"
    }
  },
  "source_url": "https://www.youtube.com/playlist?list=test"
}
"""


def test_process_job_finalize_keeps_note_path(tmp_path):
    """原来那一行记着单集笔记的路径：重新处理后照样接在行末。"""
    out_dir = tmp_path / "Conf"
    out_dir.mkdir()
    entry = {"id": "n1", "title": "Again", "url": "https://www.youtube.com/watch?v=n1", "duration": 30,
             "is_raw_session": False}
    old = {"rank": 4, "entry": dict(entry), "ok": False, "error": "上次失败", "relative_path": None,
           "speech_relative_path": None, "summary": None, "note_relative_path": "notes/Again 改过名.md"}
    with open(out_dir / ".manifest.json", "w", encoding="utf-8") as f:
        json.dump({"content_type": "summit", "entries": {"n1": old}}, f)
    with mock.patch.object(pipeline, "download_subtitle", return_value=None):
        pipeline.process_job(summit_title="Conf", source_url="https://www.youtube.com/playlist?list=test",
                             entries=[entry], output_base_dir=str(tmp_path), backend="cli", api_key="", model="",
                             lang_prefs=["en"], do_summary=False, do_overall_summary=False)
    _same(_disk(out_dir), FINALIZE_NOTE)


FINALIZE_AGENDA = """
{
  "entries": {
    "g1": {
      "rank": 1,
      "entry": {
        "id": "g1",
        "title": "Keynote",
        "url": "https://www.youtube.com/watch?v=g1",
        "duration": 90,
        "is_raw_session": false,
        "source_type": null,
        "publish_date": "20261013",
        "publish_at": "2026-10-13T09:00:00+00:00",
        "captured_at": "2026-10-14T09:00:00+00:00",
        "publish_guessed": true,
        "session_date": "2026-10-13",
        "session_type": "talk",
        "session_type_override": "keynote",
        "agenda_meta": {
          "day": "2026-10-13",
          "time": "9:00"
        },
        "sub_kind": null
      },
      "ok": false,
      "error": "未能下载到字幕（该视频可能未生成字幕，或网络出错）",
      "relative_path": null,
      "speech_relative_path": null,
      "speech_en_relative_path": null,
      "speech_lang_mode": null,
      "summary": null,
      "truncated": false,
      "updated_at": "T"
    }
  },
  "content_type": "summit",
  "source_url": "https://www.youtube.com/playlist?list=test",
  "event_dates": {
    "start": "2026-10-13",
    "end": "2026-10-13",
    "source": "agenda"
  }
}
"""


def test_process_job_finalize_agenda_fields(tmp_path):
    """条目带议程信息、猜出来的发表日期：session_date、publish_guessed 这些有才写，位置固定。"""
    entry = {"id": "g1", "title": "Keynote", "url": "https://www.youtube.com/watch?v=g1", "duration": 90,
             "is_raw_session": False, "publish_date": "20261013", "publish_at": "2026-10-13T09:00:00+00:00",
             "captured_at": "2026-10-14T09:00:00+00:00", "publish_guessed": True,
             "agenda_meta": {"day": "2026-10-13", "time": "9:00"}, "session_type_override": "keynote"}
    with mock.patch.object(pipeline, "download_subtitle", return_value=None):
        pipeline.process_job(summit_title="Conf", source_url="https://www.youtube.com/playlist?list=test",
                             entries=[entry], output_base_dir=str(tmp_path), backend="cli", api_key="", model="",
                             lang_prefs=["en"], do_summary=False, do_overall_summary=False)
    _same(_disk(tmp_path / "Conf"), FINALIZE_AGENDA)


FINALIZE_SPEECH = """
{
  "entries": {
    "s1": {
      "rank": 1,
      "entry": {
        "id": "s1",
        "title": "A talk",
        "url": "https://www.youtube.com/watch?v=s1",
        "duration": 60,
        "is_raw_session": false,
        "source_type": null,
        "publish_date": null,
        "captured_at": "2026-10-15T09:00:00+00:00",
        "session_type": "talk",
        "session_type_override": null,
        "agenda_meta": null,
        "sub_kind": "auto"
      },
      "ok": true,
      "error": null,
      "relative_path": "transcripts/001_A talk.md",
      "speech_relative_path": "speech/001_A talk.md",
      "speech_en_relative_path": "speech/001_A talk_EN.md",
      "speech_lang_mode": "separate",
      "summary": {
        "tldr": "ok",
        "body": "- point"
      },
      "truncated": false,
      "updated_at": "T"
    }
  },
  "content_type": "summit",
  "source_url": "https://www.youtube.com/watch?v=s1"
}
"""


def test_process_job_fresh_entry_with_speech(tmp_path):
    """新条目从头走一遍（字幕、小结、中英分开的整理稿都打桩，不联网）。"""
    entry = {"id": "s1", "title": "A talk", "url": "https://www.youtube.com/watch?v=s1", "duration": 60,
             "captured_at": "2026-10-15T09:00:00+00:00"}
    vtt = tmp_path / "source.vtt"
    vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nEnglish text.\n")
    with mock.patch.object(pipeline, "download_subtitle",
                           return_value={"path": str(vtt), "lang": "en", "description": "", "kind": "auto"}), \
         mock.patch.object(pipeline, "generate_speech_script",
                           return_value=({"zh": "中文正文。", "en": "English body."}, "separate")), \
         mock.patch.object(pipeline, "summarize", return_value="TLDR: ok\n- point"):
        pipeline.process_job(summit_title="Meeting", source_url=entry["url"], entries=[entry],
                             output_base_dir=str(tmp_path), backend="api", api_key="", model="model",
                             lang_prefs=["en"], do_summary=True, do_overall_summary=False,
                             do_speech_script=True, speech_lang_mode="separate")
    _same(_disk(tmp_path / "Meeting"), FINALIZE_SPEECH)


# ---------------------------------------------------------------- 补充：从磁盘补登记（_bootstrap_manifest_from_disk）

BOOTSTRAP_EN = """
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
      "updated_at": "T",
      "speech_en_relative_path": "speech/001_Talk_EN.md",
      "speech_lang_mode": "separate"
    }
  }
}
"""


def test_bootstrap_from_disk_with_english_speech(tmp_path):
    """speech/ 下还有一份 _EN.md：记进同一行的 speech_en_relative_path。"""
    out_dir, _entry, saved, summary, t_rel, s_rel = _conf(tmp_path)
    with open(os.path.join(out_dir, "speech", "001_Talk_EN.md"), "w", encoding="utf-8") as f:
        f.write(pipeline.render_speech_md(saved, "Conf", "BODY EN", None, None, summary=summary,
                                          transcript_relative_path=t_rel, speech_lang_mode="separate"))
    manifest = {"entries": {}}
    assert pipeline._bootstrap_manifest_from_disk(out_dir, manifest) is True
    _same(_text(manifest), BOOTSTRAP_EN)


BOOTSTRAP_EXISTING = """
{
  "entries": {
    "guid-1": {
      "rank": 1,
      "entry": {
        "id": "guid-1",
        "title": "Talk",
        "url": "https://www.youtube.com/watch?v=v1",
        "duration": 60
      },
      "ok": true,
      "error": "旧的",
      "summary": {
        "tldr": "",
        "body": "_（摘要生成失败：temporary error）_"
      },
      "relative_path": "transcripts/001_Talk.md",
      "speech_relative_path": "speech/001_Talk.md"
    }
  }
}
"""


def test_bootstrap_from_disk_existing_row(tmp_path):
    """按链接找到已登记的一行：不另建行，只补上没有的编号、路径。"""
    out_dir, *_ = _conf(tmp_path)
    manifest = {"entries": {"guid-1": {"rank": None, "entry": {"id": "guid-1", "title": "Talk",
                                                                "url": "https://www.youtube.com/watch?v=v1",
                                                                "duration": 0},
                                       "ok": False, "error": "旧的", "summary": None}}}
    assert pipeline._bootstrap_manifest_from_disk(out_dir, manifest) is True
    _same(_text(manifest), BOOTSTRAP_EXISTING)


# ---------------------------------------------------------------- 补充：手机存的文章、单集

SAVE_ITEM_RETRY = """
{
  "entries": {
    "a1": {
      "rank": 3,
      "entry": {
        "id": "a1",
        "title": "文章一",
        "url": "https://x.test/a1",
        "duration": 0,
        "is_raw_session": false,
        "source_type": null,
        "publish_date": "20261101",
        "categories": [
          "旧分类"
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
    },
    "a2": {
      "rank": 7,
      "entry": {
        "id": "a2"
      },
      "ok": true,
      "relative_path": "a2.md",
      "summary": null
    },
    "a3": {
      "rank": 8,
      "entry": {
        "id": "a3",
        "title": "文章三",
        "url": "https://x.test/a3",
        "duration": 0,
        "is_raw_session": false,
        "source_type": "rss",
        "publish_date": null
      },
      "ok": true,
      "error": null,
      "relative_path": "文章三.md",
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


def test_save_item_reuses_failed_row_rank(tmp_path):
    """这条以前失败过：沿用原来的编号；没有编号的失败行取最大编号加一。"""
    folder = tmp_path / "信息跟进" / "甲"
    folder.mkdir(parents=True)
    old = {"entries": {
        "a1": {"rank": 3, "entry": {"id": "a1", "title": "旧", "categories": ["旧分类"]}, "ok": False,
               "error": "抓取正文失败", "relative_path": None, "speech_relative_path": None, "summary": None},
        "a2": {"rank": 7, "entry": {"id": "a2"}, "ok": True, "relative_path": "a2.md", "summary": None},
        "a3": {"entry": {"id": "a3"}, "ok": False, "error": "x"},
    }}
    with open(folder / ".manifest.json", "w", encoding="utf-8") as f:
        json.dump(old, f, ensure_ascii=False)
    tracking.save_item(str(folder), {"id": "a1", "title": "文章一", "url": "https://x.test/a1",
                                     "publish_date": "20261101"}, dict(SUMMARY), "20261101_文章一.md", "# 一\n")
    tracking.save_item(str(folder), {"id": "a3", "title": "文章三", "url": "https://x.test/a3",
                                     "source_type": "rss"}, dict(SUMMARY), "文章三.md", "# 三\n")
    _same(_disk(folder), SAVE_ITEM_RETRY)


SAVE_EPISODE_SPEECH = """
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
      "speech_relative_path": "speech/20261103_第九期.md",
      "speech_en_relative_path": null,
      "summary": {
        "tldr": "一句",
        "body": "- 点"
      },
      "truncated": false,
      "updated_at": "T",
      "speech_lang_mode": "original",
      "note_relative_path": "notes/20261103 第九期.md"
    }
  },
  "content_type": "series"
}
"""


def test_save_episode_row_with_speech(tmp_path):
    """手机带来了整理稿：同一行补上 speech_relative_path、speech_lang_mode。"""
    folder = str(tmp_path / "节目")
    entry = {"id": "v9", "title": "第九期", "url": "https://www.youtube.com/watch?v=v9", "duration": 1800,
             "publish_date": "20261103", "publish_at": "2026-11-03T08:00:00+00:00",
             "captured_at": "2026-11-04T09:00:00+00:00"}
    tracking.save_episode(folder, entry, dict(SUMMARY), [(0.0, "Hello."), (5.0, "World.")], "en",
                          speech={"text": "整理稿正文。", "mode": "original"})
    _same(_disk(folder), SAVE_EPISODE_SPEECH)


# ---------------------------------------------------------------- 补充：信息跟进处理一条的其它路径

PROCESS_ITEM_LAST_ERROR = """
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
        "captured_at": "2026-11-05T09:00:00+00:00"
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
      "updated_at": "T",
      "last_error": "被拦了"
    }
  }
}
"""


def test_process_item_previous_ok_fails_again(tmp_path):
    """以前成功过的一条这次失败：不另建行，原行补 last_error、更新 updated_at。"""
    sub = {"id": "s", "name": "乙", "folder": str(tmp_path / "信息跟进" / "乙"), "source_type": "rss", "category": "c"}
    ok = {"id": "b1", "title": "Post one", "url": "https://y.test/b1", "source_type": "rss",
          "publish_date": "20261104", "captured_at": "2026-11-05T09:00:00+00:00"}
    with mock.patch.object(tracking, "_fetch_article", return_value={"markdown": "第一段正文。" * 20, "images": {}}), \
         mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 一句\n- 点"):
        assert tracking.process_item(sub, ok, llm=LLM, summary_length="medium", max_chars=20000)["ok"]
    with mock.patch.object(tracking, "_fetch_article", side_effect=sources.FetchBlocked("被拦了")):
        assert not tracking.process_item(sub, dict(ok), llm=LLM, summary_length="medium", max_chars=20000)["ok"]
    _same(_disk(sub["folder"]), PROCESS_ITEM_LAST_ERROR)


PROCESS_ITEM_NO_CONTENT = """
{
  "entries": {
    "m1": {
      "rank": 1,
      "entry": {
        "id": "m1",
        "title": "Member",
        "url": "https://medium.com/@a/m1",
        "duration": 0,
        "is_raw_session": false,
        "source_type": "rss",
        "publish_date": "20261106"
      },
      "ok": false,
      "error": "Medium 会员文章：订阅源里只有一句简介，全文要会员登录才能看，取不到。不再列进新内容",
      "relative_path": null,
      "speech_relative_path": null,
      "summary": null,
      "truncated": false,
      "updated_at": "T",
      "no_content": true
    }
  }
}
"""


def test_process_item_no_content_row(tmp_path):
    """Medium 会员文章只有简介：记成失败，行末带 no_content。"""
    sub = {"id": "s", "name": "乙", "folder": str(tmp_path / "信息跟进" / "乙"), "source_type": "rss", "category": "c"}
    item = {"id": "m1", "title": "Member", "url": "https://medium.com/@a/m1", "source_type": "rss",
            "publish_date": "20261106"}
    # 2026-12-01 起被拦截不再第一次就记会员文章；这里改走会员墙那条路（取到了页面，正文仍是预告），记下的行不变
    teaser = {"markdown": "一句简介。", "images": {}, "paragraphs": [(0.0, "一句简介。")]}
    with mock.patch.object(tracking, "_fetch_article", return_value=teaser), \
         mock.patch.object(sources, "_rss_excerpt_result", return_value=True), \
         mock.patch.object(tracking, "_medium_teaser_only", return_value=True):
        assert not tracking.process_item(sub, item, llm=LLM, summary_length="medium", max_chars=20000)["ok"]
    _same(_disk(sub["folder"]), PROCESS_ITEM_NO_CONTENT)
