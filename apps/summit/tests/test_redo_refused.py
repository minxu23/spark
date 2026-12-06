"""redo_speech --only-refused：只重做被模型拒绝的整理稿段落。假库在 tmp_path，模型调用全部打桩。"""
import json
import os

import pytest

from apps.summit import pipeline, redo_refused, redo_speech
from core import vault as core_vault

REFUSAL_EN = ("I'm not able to produce this rewrite as requested. The instruction is to edit the English "
              "transcript into fluent prose, but I can't reproduce substantial portions of transcribed speech.")
REFUSAL_ZH = "> ==我无法按要求产出这份改写稿。指令是把这份英文访谈记录整理成流畅的散文。=="

HEAD = """# T

- 说明：本文由 AI 基于自动字幕整理为流畅演讲稿（原文/中文对照），请以原始文字记录为准
- 单集笔记：[打开笔记](<../notes/x.md>)

## 演讲稿"""

TRANSCRIPT = """# T

- 字幕来源：YouTube 自动生成字幕（en），已去重整理

## 文字记录

{sections}"""


def _words(tag: str) -> str:
    # 每块的词都不一样，6 个词一组不会跨块重合
    return " ".join(f"{tag}{i}w{(i * 7) % 13}" for i in range(120))


SOURCE = {k: _words(f"t{k}x") for k in (1, 2, 3, 4)}


def _speaker(k: int) -> str:
    return "A" if k % 2 else "B"


def _normal(k: int) -> str:
    return f"**{_speaker(k)}**: {SOURCE[k]}\n\n> 译文{k}"


def _refused() -> str:
    return "\n\n".join([REFUSAL_EN, REFUSAL_ZH, "What I can do instead:", "> ==我可以提供的帮助包括：=="])


@pytest.fixture(autouse=True)
def small_chunks(monkeypatch):
    monkeypatch.setitem(pipeline.SPEECH_CHUNK_CHARS, "original", 1500)
    monkeypatch.setenv("SPARK_NO_BROWSER", "1")


def make_library(tmp_path, refused=(2,), tail="", body_override=None):
    lib = tmp_path / "lib"
    show = lib / "Show"
    (show / "speech").mkdir(parents=True)
    (show / "transcripts").mkdir()
    sections = "".join(f"### 🗣️ {_speaker(k)}\n\n**[0:{k:02d}](https://x?t={k})**\n{SOURCE[k]}\n\n" for k in SOURCE)
    (show / "transcripts" / "x.md").write_text(TRANSCRIPT.format(sections=sections), encoding="utf-8")
    pieces = [_refused() if k in refused else _normal(k) for k in SOURCE]
    body = body_override if body_override is not None else "\n\n".join(pieces)
    speech = show / "speech" / "x.md"
    speech.write_text(HEAD + "\n\n" + body + tail, encoding="utf-8")
    (show / ".manifest.json").write_text(json.dumps({"entries": {"x": {
        "entry": {"id": "x", "title": "T", "url": "https://x", "duration": 60},
        "relative_path": "transcripts/x.md", "speech_relative_path": "speech/x.md"}}}), encoding="utf-8")
    return lib, speech


def load(lib):
    [item] = redo_speech.scan(str(lib))
    return item


class FakeModel:
    """regenerate_original_chunk 和 translate_original_paragraphs 的替身。refuse_times：前几次调用回拒绝的话。"""

    def __init__(self, monkeypatch, refuse_times=0):
        self.calls = []
        self.refuse_times = refuse_times
        monkeypatch.setattr(pipeline, "regenerate_original_chunk", self.regenerate)
        monkeypatch.setattr(pipeline, "translate_original_paragraphs", self.translate)

    def regenerate(self, entry, paragraphs, speakers, speaker_mode, lang, k, *a, **kw):
        self.calls.append(k)
        if len(self.calls) <= self.refuse_times:
            return REFUSAL_EN
        return f"**{_speaker(k)}**: 新整理 第{k}块 第一句。\n\n新整理 第{k}块 第二句。"

    def translate(self, paras, lang, *a, **kw):
        return "\n\n".join(f"{p}\n\n> 新译文{i}" for i, p in enumerate(paras, 1))


def run(item, tmp_path, **kw):
    return redo_refused.redo_refused(item, "cli", "sonnet", backup_dir=str(tmp_path / "backup"),
                                     vault_root=str(tmp_path / "lib"), log=lambda *_: None, **kw)


# ---- 认拒绝 ----
@pytest.mark.parametrize("text", [
    "I'm not able to produce this rewrite as requested. The instruction is to edit the transcript.",
    "I can't produce this cleaned-up transcript as written.",
    "I cannot rewrite this transcript because it is copyrighted.",
    "I'm sorry, but I can't help with this request.",
    "> ==我无法按要求产出这份改写稿。指令是把这份英文访谈记录整理成流畅的散文。==",
    "抱歉，我不能按要求整理这份文字记录。",
    "很抱歉，我无法完成这份文字记录的整理。",
    "What I can do instead:",
    "- **Summarize** this section: the main arguments are that",
    "> - ==**概括**这一部分：主要观点是==",
    "Let me know which of these would help.",
])
def test_refusals_are_recognised(text):
    assert redo_refused.is_refusal_paragraph(text), text


@pytest.mark.parametrize("text", [
    "**A**: I can't remember what we did that year, but it was fun.",
    "I can't provide that kind of guarantee to players, honestly.",
    "> **A**：我无法理解这个行业为什么总是这样。",
    "The model can't rewrite itself, which is the point of the whole exercise.",
    "We cannot translate every idea into a product feature.",
    "> 我不能说我完全没有社交生活。",
    "Right, and what I can do is keep shipping.",
])
def test_normal_paragraphs_are_not_refusals(text):
    assert not redo_refused.is_refusal_paragraph(text), text


# ---- 对应 ----
def test_plan_finds_only_the_refused_block(tmp_path):
    lib, _ = make_library(tmp_path, tail="\n\n## 读后感\n\n好。\n\n[^note-1]: 批注")
    p = redo_refused.plan(load(lib))
    [b] = p["blocks"]
    assert (b["first"], b["last"], b["chunks"]) == (2, 5, [2])      # 第 1 块 2 段，拒绝块 4 段
    assert len(b["paragraphs"]) == 4
    assert p["problems"] == []
    assert p["paragraphs"] == 2 + 4 + 2 + 2                           # 读后感以后不算演讲稿


@pytest.mark.parametrize("refused,chunks", [((1,), [1]), ((4,), [4]), ((2, 3), [2, 3])])
def test_block_position_maps_to_chunk_numbers(tmp_path, refused, chunks):
    lib, _ = make_library(tmp_path, refused=refused)
    [b] = redo_refused.plan(load(lib))["blocks"]
    assert b["chunks"] == chunks


def test_unmappable_refusal_is_reported_not_guessed(tmp_path, monkeypatch):
    # 拒绝段前面的段落对不上任何一块：认不出属于第几块，不动
    body = "**A**: totally unrelated words nobody said anywhere in the source\n\n" + _refused() + "\n\n" + _normal(3)
    lib, speech = make_library(tmp_path, body_override=body)
    before = speech.read_bytes()
    model = FakeModel(monkeypatch)
    report = run(load(lib), tmp_path)
    assert report["blocks"] == 0 and len(report["problems"]) == 1
    assert model.calls == [] and speech.read_bytes() == before


# ---- 重做 ----
def test_only_refused_block_is_replaced_and_rest_is_byte_identical(tmp_path, monkeypatch):
    tail = f"\n\n## 读后感\n\n好。\n\n[^note-1]: 批注"
    lib, speech = make_library(tmp_path, tail=tail)
    before = speech.read_text(encoding="utf-8")
    item = load(lib)
    model = FakeModel(monkeypatch)
    report = run(item, tmp_path)
    after = speech.read_text(encoding="utf-8")
    assert model.calls == [2]
    start = before.index(REFUSAL_EN)
    end = before.index("我可以提供的帮助包括：==") + len("我可以提供的帮助包括：==")
    assert after.startswith(before[:start])
    assert after.endswith(before[end:])
    mid = after[start:len(after) - len(before[end:])]
    assert "新整理 第2块 第一句" in mid and "新译文" in mid and "I'm not able" not in mid
    assert report["replaced"][0]["old_paragraphs"] == 4 and report["still_refused"] == []
    # 备份是原文件，且在库外
    assert open(report["backup"], encoding="utf-8").read() == before
    assert not report["backup"].startswith(str(tmp_path / "lib"))
    assert not os.path.exists(str(speech) + ".tmp")


def test_still_refused_keeps_original_and_retries_at_most_twice(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    before = speech.read_bytes()
    model = FakeModel(monkeypatch, refuse_times=99)
    report = run(load(lib), tmp_path)
    assert model.calls == [2, 2, 2]                       # 第一次 + 重试 2 次
    assert report["replaced"] == [] and len(report["still_refused"]) == 1
    assert report["still_refused"][0]["chunks"] == [2]
    assert speech.read_bytes() == before                  # 没写文件
    assert report["backup"] == "" and not (tmp_path / "backup").exists()


def test_succeeds_on_retry(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    model = FakeModel(monkeypatch, refuse_times=2)
    report = run(load(lib), tmp_path)
    assert model.calls == [2, 2, 2] and len(report["replaced"]) == 1
    assert "新整理 第2块" in speech.read_text(encoding="utf-8")


def test_raw_transcript_fallback_counts_as_still_refused(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    before = speech.read_bytes()
    item = load(lib)
    chunk = pipeline.speech_chunks(item["paragraphs"], item["speakers"], item["speaker_mode"])[1]
    FakeModel(monkeypatch).regenerate = None
    monkeypatch.setattr(pipeline, "regenerate_original_chunk", lambda *a, **kw: pipeline._raw_chunk_text(chunk))
    monkeypatch.setattr(pipeline, "translate_original_paragraphs", lambda *a, **kw: "")
    report = run(item, tmp_path)
    assert len(report["still_refused"]) == 1 and speech.read_bytes() == before


def test_two_adjacent_refused_chunks_are_one_block(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path, refused=(2, 3))
    model = FakeModel(monkeypatch)
    report = run(load(lib), tmp_path)
    assert model.calls == [2, 3] and len(report["replaced"]) == 1
    text = speech.read_text(encoding="utf-8")
    assert "新整理 第2块" in text and "新整理 第3块" in text and REFUSAL_EN not in text
    assert SOURCE[1] in text and SOURCE[4] in text


def test_multi_chunk_regeneration_uses_the_original_prompt(tmp_path, monkeypatch):
    lib, _ = make_library(tmp_path)
    item = load(lib)
    prompts = []

    def fake(prompt, backend, **kw):
        prompts.append((prompt, kw.get("cache_dir"), kw.get("force")))
        return "**B**: The cleaned sentence."

    monkeypatch.setattr(pipeline, "_cached_summarize", fake)
    out = pipeline.regenerate_original_chunk(item["row"]["entry"], item["paragraphs"], item["speakers"],
                                             item["speaker_mode"], item["lang"], 2, "cli", "", "sonnet")
    assert out == "**B**: The cleaned sentence."
    assert len(prompts) == 1                              # 只整理第 2 块
    prompt = prompts[0][0]
    assert "第 2/4 部分" in prompt and SOURCE[2][:40] in prompt and SOURCE[1][:40] not in prompt


# ---- 划线 ----
def test_highlights_are_rewrapped_when_found_and_reported_when_not(tmp_path, monkeypatch):
    body = "\n\n".join([
        _normal(1),
        REFUSAL_EN,
        "> ==我无法按要求产出这份改写稿==，然后 ==新整理 第2块 第一句==[^note-2]",
        "What I can do instead:",
        _normal(3),
        _normal(4),
    ])
    body = body.replace(f"> 译文3", f"> ==译文3==[^note-1]")   # 块外的划线和批注
    lib, speech = make_library(tmp_path, body_override=body, tail="\n\n[^note-1]: 外面的批注\n[^note-2]: 里面的批注")
    FakeModel(monkeypatch)
    report = run(load(lib), tmp_path)
    text = speech.read_text(encoding="utf-8")
    assert "==新整理 第2块 第一句==[^note-2]" in text            # 找得回来，批注号跟着
    assert "==译文3==[^note-1]" in text                          # 块外的不动
    assert [m["text"] for m in report["missed_marks"]] == ["我无法按要求产出这份改写稿"]
    assert report["missed_marks"][0]["paragraph"] == 4
    assert "我无法按要求" not in text.split("## 演讲稿")[1]        # 找不到的不补
    assert text.endswith("[^note-1]: 外面的批注\n[^note-2]: 里面的批注")   # 脚注原样


# ---- 入口 ----
def test_dry_run_writes_nothing_and_never_calls_the_model(tmp_path, monkeypatch, capsys):
    lib, speech = make_library(tmp_path, body_override="\n\n".join(
        [_normal(1), REFUSAL_EN, "> ==我无法按要求产出这份改写稿。==", "What I can do instead:", _normal(3), _normal(4)]))
    before = speech.read_bytes()
    monkeypatch.setattr(core_vault, "spark_dir", lambda *a: str(lib))

    def boom(*a, **kw):
        raise AssertionError("dry-run 不该调模型")

    monkeypatch.setattr(pipeline, "regenerate_original_chunk", boom)
    monkeypatch.setattr(pipeline, "translate_original_paragraphs", boom)
    rc = redo_speech.main(["--file", str(speech), "--only-refused", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "拒绝块 1 处" in out and "第 3-5 段" in out and "我无法按要求产出这份改写稿" in out and "划线" in out
    assert speech.read_bytes() == before
    assert not (tmp_path / "backup").exists()


def test_backup_dir_inside_library_is_rejected(tmp_path, monkeypatch, capsys):
    lib, speech = make_library(tmp_path)
    before = speech.read_bytes()
    monkeypatch.setattr(core_vault, "spark_dir", lambda *a: str(lib))
    monkeypatch.setattr(core_vault, "vault_root", lambda: str(lib))
    FakeModel(monkeypatch)
    inside = lib / "Show" / "backup"
    assert redo_speech.main(["--file", str(speech), "--only-refused", "--backup-dir", str(inside)]) == 1
    assert "笔记库" in capsys.readouterr().err
    assert speech.read_bytes() == before and not inside.exists()
    with pytest.raises(ValueError):
        redo_refused.check_backup_dir(str(lib), str(lib))
    with pytest.raises(ValueError):
        redo_refused.redo_refused(load(lib), "cli", "sonnet", backup_dir=str(lib / "b"), vault_root=str(lib))
    assert speech.read_bytes() == before
    assert redo_refused.check_backup_dir(str(tmp_path / "out"), str(lib)) == os.path.realpath(tmp_path / "out")


def test_backup_dir_is_required_without_dry_run(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    monkeypatch.setattr(core_vault, "spark_dir", lambda *a: str(lib))
    with pytest.raises(SystemExit):
        redo_speech.main(["--file", str(speech), "--only-refused"])


def test_cli_replaces_and_backs_up(tmp_path, monkeypatch, capsys):
    lib, speech = make_library(tmp_path)
    monkeypatch.setattr(core_vault, "spark_dir", lambda *a: str(lib))
    monkeypatch.setattr(core_vault, "vault_root", lambda: str(lib))
    FakeModel(monkeypatch)
    rc = redo_speech.main(["--file", str(speech), "--only-refused", "--backup-dir", str(tmp_path / "bk")])
    assert rc == 0
    assert "换掉 1 处" in capsys.readouterr().out
    assert (tmp_path / "bk" / "x.md").exists()
    assert REFUSAL_EN not in speech.read_text(encoding="utf-8")


def test_readback_mismatch_restores_the_backup(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    before = speech.read_bytes()
    FakeModel(monkeypatch)
    real_replace = os.replace

    def bad_replace(src, dst):
        real_replace(src, dst)
        with open(dst, "a", encoding="utf-8") as f:   # 模拟写回后文件和写进去的不一样
            f.write("extra")

    monkeypatch.setattr(redo_refused.os, "replace", bad_replace)
    with pytest.raises(pipeline.SummarizeError):
        run(load(lib), tmp_path)
    monkeypatch.undo()
    assert speech.read_bytes() == before


def test_file_changed_during_redo_is_not_overwritten(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    model = FakeModel(monkeypatch)
    original = model.regenerate

    def regenerate_and_edit(*a, **kw):
        out = original(*a, **kw)
        speech.write_text(speech.read_text(encoding="utf-8") + "\n\n我中途加的一行", encoding="utf-8")
        return out

    monkeypatch.setattr(pipeline, "regenerate_original_chunk", regenerate_and_edit)
    with pytest.raises(pipeline.SummarizeError, match="被改过"):
        run(load(lib), tmp_path)
    assert speech.read_text(encoding="utf-8").endswith("我中途加的一行")
    assert REFUSAL_EN in speech.read_text(encoding="utf-8")
    assert not (tmp_path / "backup").exists()


def test_oversized_block_is_not_trusted(tmp_path):
    # 拒绝段后面 70 个对不上文字记录的段落：后面没有锚点，块会吞到文末，超过 60 段
    filler = "\n\n".join(f"filler paragraph number {i} nothing like the source" for i in range(70))
    lib, speech = make_library(tmp_path, body_override=_normal(1) + "\n\n" + REFUSAL_EN + "\n\n" + filler)
    p = redo_refused.plan(load(lib))
    assert p["blocks"] == [] and "过大" in p["problems"][0]["reason"]


def test_chinese_wu_fa_without_rewrite_words_is_not_a_refusal():
    for text in ["> **A**：我无法想象那个时候的感觉。", "我不能保证这个游戏一定成功。",
                 "抱歉，我无法回答这个问题，因为涉及合同。", "我无法处理好家庭和工作的关系。"]:
        assert not redo_refused.is_refusal_paragraph(text), text


# ---- 备份目录判断：大小写、Unicode 规范化、符号链接、inode ----
def _vault(tmp_path, name):
    lib = tmp_path / name
    lib.mkdir()
    return lib


@pytest.fixture
def path_only(monkeypatch):
    """只测路径字符串比较：realpath 原样返回（大小写不敏感的盘上它会替我们改回真实大小写），inode 检查关掉。"""
    monkeypatch.setattr(os.path, "realpath", lambda p, **kw: os.fspath(p))
    monkeypatch.setattr(redo_refused, "_same_inode_as_ancestor", lambda *a: False)


def test_backup_dir_case_variant_of_library_is_rejected(tmp_path, path_only):
    lib = _vault(tmp_path, "MyVault")
    with pytest.raises(ValueError, match="笔记库"):
        redo_refused.check_backup_dir(str(tmp_path / "myvault" / "b"), str(lib))
    with pytest.raises(ValueError, match="笔记库"):
        redo_refused.check_backup_dir(str(tmp_path / "MYVAULT"), str(lib))


def test_backup_dir_nfd_form_of_library_is_rejected(tmp_path, path_only):
    import unicodedata
    name = "café"   # NFC：é 一个码点
    lib = _vault(tmp_path, name)
    nfd = unicodedata.normalize("NFD", name)
    assert nfd != name
    with pytest.raises(ValueError, match="笔记库"):
        redo_refused.check_backup_dir(str(tmp_path / nfd / "b"), str(lib))


def test_backup_dir_symlink_into_library_is_rejected(tmp_path):
    lib = _vault(tmp_path, "lib2")
    link = tmp_path / "link"
    link.symlink_to(lib)
    with pytest.raises(ValueError, match="笔记库"):
        redo_refused.check_backup_dir(str(link / "b"), str(lib))


def test_backup_dir_hardlink_style_alias_is_rejected_by_inode(tmp_path, monkeypatch):
    # 路径看不出在库里，但某一级上级和库根是同一个 inode（另一个挂载点、硬链接目录）
    lib = _vault(tmp_path, "lib3")
    alias = _vault(tmp_path, "elsewhere")
    real_stat = os.stat
    lib_st = real_stat(lib)

    def fake_stat(p, *a, **kw):
        if os.fspath(p) == str(alias):
            return lib_st
        return real_stat(p, *a, **kw)
    monkeypatch.setattr(os, "stat", fake_stat)
    with pytest.raises(ValueError, match="笔记库"):
        redo_refused.check_backup_dir(str(alias / "not" / "yet" / "there"), str(lib))


def test_backup_dir_outside_library_and_missing_passes_with_realpath(tmp_path):
    lib = _vault(tmp_path, "lib4")
    out = tmp_path / "a" / "b" / "c"
    assert not out.exists()
    assert redo_refused.check_backup_dir(str(out), str(lib)) == os.path.realpath(out)
    # 库名只是前缀相同的兄弟目录，不算在库里
    sib = tmp_path / "lib4-backup"
    assert redo_refused.check_backup_dir(str(sib), str(lib)) == os.path.realpath(sib)


# ---- CRLF 整理稿 ----
def test_crlf_speech_keeps_untouched_paragraphs_byte_identical(tmp_path, monkeypatch):
    lib, speech = make_library(tmp_path)
    original = speech.read_bytes().replace(b"\n", b"\r\n")
    speech.write_bytes(original)
    item = load(lib)
    FakeModel(monkeypatch)
    report = run(item, tmp_path)
    assert report["replaced"] and report["still_refused"] == []
    after = speech.read_bytes()
    start = original.index(REFUSAL_EN.encode())
    end = original.index("我可以提供的帮助包括：==".encode()) + len("我可以提供的帮助包括：==".encode())
    assert after.startswith(original[:start])
    assert after.endswith(original[end:])
    assert b"\r\n" in original[:start] and b"\r\n" in original[end:]
    mid = after[start:len(after) - len(original[end:])]
    assert "新整理 第2块".encode() in mid
    assert b"\n" not in mid.replace(b"\r\n", b"")   # 新块里没有裸 \n
    assert open(report["backup"], "rb").read() == original
