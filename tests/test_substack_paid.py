"""Substack 付费文章不收（core/sources.substack_paid_teaser、apps/summit/tracking.process_item）。
HTML 都是自己编的。不联网、不调模型。"""

import json
import os
from unittest import mock

import pytest

from apps.summit import pipeline, tracking
from core import clips, organize_rules, series_fold as sf, sources, tag_organize

LLM = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}
URL = "https://writer.substack.com/p/some-post"
BODY = "<p>" + "The first half of a made up post about gardening tools and soil. " * 4 + "</p>"
READ_MORE = '\n<p> <a href="{u}"> Read more </a> </p>\n  '


def paid_html(url=URL):
    return BODY + READ_MORE.format(u=url)


def ent(html, url=URL, eid="p1", **kw):
    return dict({"id": eid, "title": "Made up post", "url": url, "source_type": "rss",
                 "publish_date": "20261101", "rss_content_html": html}, **kw)


@pytest.fixture
def sub(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "_http_get", mock.Mock(side_effect=AssertionError("不该联网")))
    monkeypatch.setattr(clips, "download_images", lambda images, root="", write_guard=None: (0, len(images)))
    monkeypatch.setattr(sources, "BLOCKED_RETRY_DELAY", 0)
    monkeypatch.setattr(tracking, "_network_down", lambda: False)
    spark = tmp_path / "Spark"
    (spark / "剪藏").mkdir(parents=True)
    return {"id": "s1", "name": "Writer", "folder": str(spark / "信息跟进" / "Writer"), "source_type": "rss"}


def rows(sub):
    return pipeline._load_manifest(sub["folder"])["entries"]


def files(sub):
    return sorted(f for f in os.listdir(sub["folder"]) if f.endswith(".md")) if os.path.isdir(sub["folder"]) else []


def run(sub, e):
    """付费文章多的订阅：run_batch 给条目标上 paid_skip，付费的不收。"""
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
        return tracking.process_item(sub, dict(e, **{tracking.PAID_SKIP_KEY: True}), llm=LLM, summary_length="medium", max_chars=0)


def test_paid_entry_detected_and_recorded(sub):
    e = ent(paid_html())
    assert sources.substack_paid_teaser(e)
    got = run(sub, e)
    assert not got["ok"] and got["error"] == sources.PAID_ONLY_NOTE == tracking.PAID_ONLY_NOTE
    row = rows(sub)["p1"]
    assert row["no_content"] is True and not row["ok"]
    assert files(sub) == []
    sources._http_get.assert_not_called()


def test_free_substack_entry_not_paid():
    html = BODY + '<p><a href="https://writer.substack.com/subscribe">Subscribe now</a></p>'
    assert not sources.substack_paid_teaser(ent(html))


def test_non_substack_read_more_not_paid():
    url = "https://blog.example.com/post"
    assert not sources.substack_paid_teaser(ent(paid_html(url), url=url))


def test_read_more_to_other_post_not_paid():
    assert not sources.substack_paid_teaser(ent(paid_html("https://writer.substack.com/p/other")))


def test_custom_domain_with_substack_cdn_is_paid():
    url = "https://blog.example.org/p/post"
    html = '<p><img src="https://substackcdn.com/image/x.png"></p>' + paid_html(url)
    assert sources.substack_paid_teaser(ent(html, url=url))


def test_link_compare_ignores_query_and_trailing_slash():
    assert sources.substack_paid_teaser(ent(paid_html(URL + "/?utm_source=x"), url=URL))


def test_read_more_not_last_block_or_with_extra_text_not_paid():
    assert not sources.substack_paid_teaser(ent(paid_html() + "<p>P.S. thanks for reading.</p>"))
    html = BODY + f'<p>Keep going: <a href="{URL}">Read more</a></p>'
    assert not sources.substack_paid_teaser(ent(html))


def test_non_rss_entry_not_paid():
    assert not sources.substack_paid_teaser(dict(ent(paid_html()), source_type="article"))


def test_previously_saved_entry_row_and_file_untouched(sub):
    free = BODY + '<p><a href="https://writer.substack.com/subscribe">Subscribe now</a></p>'
    with mock.patch.object(pipeline, "_cached_summarize",
                           return_value="TLDR: t\nTAGS: a\n- x"):
        first = tracking.process_item(sub, ent(free), llm=LLM, summary_length="medium", max_chars=0)
    assert first["ok"]
    rel = first["relative_path"]
    path = os.path.join(sub["folder"], rel)
    before = open(path, encoding="utf-8").read()
    got = run(sub, ent(paid_html()))
    assert not got["ok"] and got["error"] == sources.PAID_ONLY_NOTE
    row = rows(sub)["p1"]
    assert "no_content" not in row and row["relative_path"] == rel
    assert open(path, encoding="utf-8").read() == before


def test_paid_skip_after_saved_keeps_whole_row_and_file(sub):
    """付费多的订阅里，以前存成过的付费条目再处理一次：只记 note，不加 no_content，其余字段和笔记文件都不动。"""
    import copy
    free = BODY + '<p><a href="https://writer.substack.com/subscribe">Subscribe now</a></p>'
    with mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: t\nTAGS: a\n- x"):
        first = tracking.process_item(sub, ent(free), llm=LLM, summary_length="medium", max_chars=0)
    assert first["ok"]
    path = os.path.join(sub["folder"], first["relative_path"])
    os.utime(path, (1_000_000_000, 1_000_000_000))
    text, mtime = open(path, encoding="utf-8").read(), os.stat(path).st_mtime_ns
    old = copy.deepcopy(rows(sub)["p1"])
    assert old["ok"] and "no_content" not in old
    sources._http_get.reset_mock()
    got = run(sub, ent(paid_html()))   # run：调模型会抛 AssertionError
    assert not got["ok"] and got["error"] == sources.PAID_ONLY_NOTE
    assert got["relative_path"] == first["relative_path"]
    row = rows(sub)["p1"]
    assert "no_content" not in row
    assert row["ok"] is True and row["relative_path"] == old["relative_path"]
    changed = {k for k in set(row) | set(old) if row.get(k) != old.get(k)}
    assert changed <= {"last_error", "updated_at"}, changed
    assert row["last_error"] == sources.PAID_ONLY_NOTE
    assert open(path, encoding="utf-8").read() == text
    assert os.stat(path).st_mtime_ns == mtime
    assert files(sub) == [first["relative_path"]]
    sources._http_get.assert_not_called()


# ---------------------------------------------------------------- 比例：付费的多不多

def feed(paid_n, total, base=URL):
    """total 条，其中 paid_n 条付费；日期从新到旧。"""
    out = []
    for i in range(total):
        u = f"https://writer.substack.com/p/post-{i}"
        html = paid_html(u) if i < paid_n else BODY + '<p><a href="https://writer.substack.com/subscribe">Subscribe now</a></p>'
        out.append(ent(html, url=u, eid=f"p{i}", publish_date=f"2026{12 - i // 28:02d}{28 - i % 28:02d}"))
    return out


@pytest.mark.parametrize("paid_n,total,want", [
    (6, 20, False), (10, 20, True), (9, 20, False), (11, 20, True),
    (5, 9, False), (9, 9, False), (1, 2, False), (2, 4, False), (0, 0, False),   # 样本不到 10 条：一律收下
    (5, 10, True), (4, 10, False),
])
def test_paid_mostly_ratio(paid_n, total, want):
    assert sources.paid_mostly(feed(paid_n, total)) is want


def test_ratio_uses_newest_twenty_only():
    rows = feed(0, 30)
    for i in range(20, 30):   # 最老的 10 条全是付费：不进样本
        rows[i] = dict(rows[i], rss_content_html=paid_html(rows[i]["url"]))
    assert not sources.paid_mostly(rows)
    rows2 = feed(0, 30)
    for i in range(10):       # 最新的 10 条付费，样本 20 条正好一半
        rows2[i] = dict(rows2[i], rss_content_html=paid_html(rows2[i]["url"]))
    assert sources.paid_mostly(rows2)


# ---------------------------------------------------------------- 收下的付费文章

LONG_BODY = "".join(f"<p>Made up paragraph {i} about gardening tools, soil and watering schedules in a small yard.</p>" for i in range(8))


def kept_entry():
    return ent(LONG_BODY + READ_MORE.format(u=URL))


def llm_reply(prompt, *a, **kw):
    if prompt.startswith("把下面编号的英文段落"):
        import re
        nums = re.findall(r"^\[(\d+)\]", prompt.split("===== 原文 =====")[1], re.M)
        return "\n".join(f"[{n}] 译文{n}" for n in nums)
    return "TLDR: 园艺工具\nTAGS: 园艺\n- 要点一\n- 要点二"


def test_kept_paid_article_has_flag_no_read_more_no_network_no_slot(sub, monkeypatch):
    slot = mock.Mock(side_effect=AssertionError("不该占补全文名额"))
    monkeypatch.setattr(sources, "_take_fulltext_slot", slot)
    e = kept_entry()
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        got = tracking.process_item(sub, e, llm=LLM, summary_length="medium", max_chars=0)
    assert got["ok"], got
    text = open(os.path.join(sub["folder"], got["relative_path"]), encoding="utf-8").read()
    head = text.split("\n---\n", 1)[0]
    assert "\npaid: true" in head
    assert "Read more" not in text
    assert "Made up paragraph 7" in text
    sources._http_get.assert_not_called()
    slot.assert_not_called()


def test_free_article_has_no_paid_flag(sub):
    free = ent(LONG_BODY + '<p><a href="https://writer.substack.com/subscribe">Subscribe now</a></p>')
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        got = tracking.process_item(sub, free, llm=LLM, summary_length="medium", max_chars=0)
    assert got["ok"]
    assert "paid:" not in open(os.path.join(sub["folder"], got["relative_path"]), encoding="utf-8").read()


def test_run_batch_marks_skip_by_ratio(sub):
    seen = {}

    def fake_process(s, e, **kw):
        seen[e["id"]] = e.get(tracking.PAID_SKIP_KEY, False)
        return {"ok": False, "error": "x"}
    for paid_n, want in ((6, False), (10, True)):
        seen.clear()
        es = feed(paid_n, 20)
        with mock.patch.object(tracking, "list_entries", return_value={"entries": es}), \
             mock.patch.object(tracking, "process_item", side_effect=fake_process), \
             mock.patch.object(tracking, "folder_tags", return_value=[]):
            tracking.run_batch([(sub, [e["id"] for e in es])], output_dir=os.path.dirname(os.path.dirname(sub["folder"])),
                               llm={}, make_brief=False)
        assert set(seen.values()) == {want}, paid_n


def test_run_batch_few_paid_keeps_and_many_paid_skips_end_to_end(sub):
    outdir = os.path.dirname(os.path.dirname(sub["folder"]))

    def mixed(n_paid):
        es = []
        for i in range(10):
            u = f"https://writer.substack.com/p/e{i}"
            body = LONG_BODY.replace("Made up", f"Made up {i}")
            es.append(ent(body + (READ_MORE.format(u=u) if i < n_paid else ""), url=u, eid=f"e{i}",
                          title=f"Post {i}", publish_date=f"202611{20 - i:02d}"))
        return es
    es = mixed(3)
    with mock.patch.object(tracking, "list_entries", return_value={"entries": es}), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        res = tracking.run_batch([(sub, [e["id"] for e in es])], output_dir=outdir, llm=LLM, make_brief=False)
    assert res["processed"] == 10 and sum(1 for r in rows(sub).values() if r["ok"]) == 10
    # 另一个订阅：一半以上付费
    sub2 = dict(sub, folder=sub["folder"] + "2", id="s2")
    es = mixed(6)
    with mock.patch.object(tracking, "list_entries", return_value={"entries": es}), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        res = tracking.run_batch([(sub2, [e["id"] for e in es])], output_dir=outdir, llm=LLM, make_brief=False)
    assert res["processed"] == 4
    assert sum(1 for r in rows(sub2).values() if r.get("no_content")) == 6


# ---------------------------------------------------------------- 列表行和折叠规则

@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    (v / "Spark").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    return str(v)


def make_feed_sub(vault, name, paid_titles, free_titles=()):
    folder = os.path.join(vault, "Spark", "信息", name)
    os.makedirs(folder, exist_ok=True)
    for i, (t, paid) in enumerate([(t, True) for t in paid_titles] + [(t, False) for t in free_titles]):
        lines = ["---", f'title: "{t}"', f'source: "{name}"', f'url: "https://{name}/p/{i}"', "published: 2026-11-%02d" % (i + 1),
                 "clipped: 2026-11-%02d" % (i + 1), 'tldr: "一句话"']
        if paid:
            lines.append("paid: true")
        lines += ["---", "", f"# {t}", "", "## 正文", "", "正文" * 40, ""]
        with open(os.path.join(folder, f"202611{i + 1:02d}_{t}.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    return folder


def test_clip_item_and_library_carry_paid(vault):
    make_feed_sub(vault, "writer", ["甲", "乙"], ["丙"])
    items = clips.load_clips(vault, "Spark/信息/writer")
    assert sorted((c["title"], c["paid"]) for c in items) == [("丙", False), ("乙", True), ("甲", True)]
    lib = tag_organize._library(vault)
    assert sorted((e["title"], e["paid"]) for e in lib["entries"]) == [("丙", False), ("乙", True), ("甲", True)]


def test_list_row_has_paid_and_fold_rule_matches(vault):
    from apps.read import server
    with server.app.test_request_context("/"):
        _list_row_body(vault, server)


def _list_row_body(vault, server):
    folder = make_feed_sub(vault, "writer", ["甲", "乙"], ["丙"])
    c = next(x for x in clips.load_clips(vault, "Spark/信息/writer") if x["title"] == "甲")
    item = server._clip_json(c, "信息/writer", set(), "writer", set())
    assert item["paid"] is True
    free = next(x for x in clips.load_clips(vault, "Spark/信息/writer") if x["title"] == "丙")
    assert "paid" not in server._clip_json(free, "信息/writer", set(), "writer", set())
    organize_rules.add("Writer 付费文章", {"types": ["track"], "folder": "信息/writer", "paid": True}, vault)
    rows_ = [{"id": "信息/writer/a.md", "title": "甲", "paid": True}, {"id": "信息/writer/b.md", "title": "丙"},
             {"id": "信息/other/c.md", "title": "x", "paid": True}]
    organize_rules.annotate(rows_, vault)
    assert [bool(r.get("fold")) for r in rows_] == [True, False, False]


def test_where_paid_only_true_and_describe():
    assert tag_organize._where({"folder": "信息/w", "paid": True}, "fold") == {"folder": "信息/w", "paid": True}
    for bad in (False, "true", 1, None):
        with pytest.raises(tag_organize.OrganizeError):
            tag_organize._where({"folder": "信息/w", "paid": bad}, "fold")
    assert "付费文章（只有前半篇）" in tag_organize.describe_where({"paid": True})
    assert "付费文章（只有前半篇）" in tag_organize.plain_where({"paid": True}, 3)


# ---------------------------------------------------------------- 自动建折叠规则

NOW = 1796500000.0
PAID_WHERE = {"types": ["track"], "folder": "信息/writer", "paid": True}


def test_auto_rule_first_time_then_not_again(vault):
    folder = make_feed_sub(vault, "writer", ["甲", "乙"], ["丙"])
    res = sf.run_paid(folder, "Writer", first=True, now=NOW)
    assert [(c["name"], c["count"]) for c in res["created"]] == [("Writer 付费文章", 2)]
    rules = organize_rules.load(vault)
    assert len(rules) == 1 and rules[0]["where"] == PAID_WHERE and rules[0]["name"] == "Writer 付费文章"
    auto = sf._list(sf._read(), "auto")
    assert len(auto) == 1 and auto[0]["where"] == PAID_WHERE and auto[0]["rule_id"] == rules[0]["id"] and auto[0]["seen"] is False
    n = sf.notices(vault)
    assert n[0]["kind"] == "created" and n[0]["action"] == "撤销" and "付费文章" in n[0]["text"]
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == []
    assert len(organize_rules.load(vault)) == 1


def test_auto_rule_name_capped(vault):
    assert len(sf.paid_name("A" * 40)) <= sf.NAME_MAX and sf.paid_name("A" * 40).endswith("付费文章")


def test_no_paid_articles_no_rule(vault):
    folder = make_feed_sub(vault, "writer", [], ["丙"])
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == [] and organize_rules.load(vault) == []


def test_undo_then_never_again(vault):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    sf.run_paid(folder, "Writer", now=NOW)
    nid = sf.notices(vault)[0]["id"]
    sf.undo(nid, vault, NOW)
    assert organize_rules.load(vault) == []
    assert sf._list(sf._read(), "deleted")[0]["where"] == PAID_WHERE
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == [] and organize_rules.load(vault) == []


def test_covering_rule_blocks(vault):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    organize_rules.add("整个订阅", {"types": ["track"], "folder": "信息/writer"}, vault)
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == []
    assert len(organize_rules.load(vault)) == 1


def test_title_rule_does_not_cover_paid_rule(vault):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    organize_rules.add("标题组", {"types": ["track"], "folder": "信息/writer", "title_contains": "乙"}, vault)
    assert len(sf.run_paid(folder, "Writer", now=NOW)["created"]) == 1


def test_rules_full_blocks(vault, monkeypatch):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    monkeypatch.setattr(organize_rules, "MAX_RULES", 1)
    organize_rules.add("别的", {"types": ["clip"]}, vault)
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == []


def test_title_series_and_paid_records_independent(vault):
    folder = make_feed_sub(vault, "writer", ["Weekly 001", "Weekly 002", "Weekly 003"], ["Other"])
    title_where = {"types": ["track"], "folder": "信息/writer", "title_contains": "Weekly"}
    assert sf._key(title_where) != sf._key(PAID_WHERE)
    # 先有标题系列的记录：不影响付费这条
    sf._record("deleted", {"vault": sf.vault_key(vault), "where": title_where, "folder": "信息/writer", "at": NOW})
    assert len(sf.run_paid(folder, "Writer", now=NOW)["created"]) == 1
    # 记录互不覆盖：两种记录同时留着
    sf._record("deleted", {"vault": sf.vault_key(vault), "where": PAID_WHERE, "folder": "信息/writer", "at": NOW})
    deleted = sf._list(sf._read(), "deleted")
    assert len(deleted) == 2


def test_after_batch_builds_paid_rule_without_model(vault, monkeypatch):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    res = sf.after_batch({"folder": folder, "name": "Writer"}, 1, None)   # 没配模型：认标题系列也不调，付费这条照建
    assert [c["name"] for c in res["created"]] == ["Writer 付费文章"]


def test_bad_store_and_bad_rules_file_skip(vault):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    os.makedirs(os.path.dirname(sf.store_path()), exist_ok=True)
    with open(sf.store_path(), "w", encoding="utf-8") as f:
        f.write("{坏")
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == [] and organize_rules.load(vault) == []
    with open(sf.store_path(), "w", encoding="utf-8") as f:
        f.write(json.dumps({"version": 1}))
    with open(organize_rules.rules_path(vault), "w", encoding="utf-8") as f:
        f.write("{坏")
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == []


def test_record_write_failure_removes_rule(vault, monkeypatch):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    monkeypatch.setattr(sf, "_record", mock.Mock(side_effect=sf.SeriesError("写不进")))
    assert sf.run_paid(folder, "Writer", now=NOW)["created"] == [] and organize_rules.load(vault) == []


# ---------------------------------------------------------------- 审查后的修补

def test_short_public_part_records_no_content_instead_of_failing(sub):
    """公开部分太短（取不出正文）的付费文章收下时：记 PAID_ONLY_NOTE + no_content，不每次检查都失败。"""
    e = ent("<p>Tiny.</p>" + READ_MORE.format(u=URL))
    assert sources.substack_paid_teaser(e)
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
        got = tracking.process_item(sub, e, llm=LLM, summary_length="medium", max_chars=0)
    assert not got["ok"] and got["error"] == sources.PAID_ONLY_NOTE
    assert rows(sub)["p1"]["no_content"] is True
    assert files(sub) == []
    sources._http_get.assert_not_called()


def test_short_public_part_after_saved_keeps_row(sub):
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        first = tracking.process_item(sub, kept_entry(), llm=LLM, summary_length="medium", max_chars=0)
    assert first["ok"]
    import shutil
    shutil.rmtree(os.path.join(sub["folder"], ".cache"))   # 第一次存下的正文缓存不算：这次订阅源里只剩一小段
    got = tracking.process_item(sub, ent("<p>Tiny.</p>" + READ_MORE.format(u=URL)), llm=LLM, summary_length="medium", max_chars=0)
    assert not got["ok"] and got["error"] == sources.PAID_ONLY_NOTE
    row = rows(sub)["p1"]
    assert "no_content" not in row and row["relative_path"] == first["relative_path"]


def test_process_item_does_not_change_entry_and_second_run_still_paid(sub):
    e = kept_entry()
    before = dict(e)
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        first = tracking.process_item(sub, e, llm=LLM, summary_length="medium", max_chars=0)
    assert first["ok"] and e["rss_content_html"] == before["rss_content_html"]
    assert sources.substack_paid_teaser(e)
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_reply):
        second = tracking.process_item(sub, e, llm=LLM, summary_length="medium", max_chars=0)
    assert second["ok"]
    assert "\npaid: true" in open(os.path.join(sub["folder"], second["relative_path"]), encoding="utf-8").read().split("\n---\n", 1)[0]


def test_after_batch_each_part_runs_when_the_other_fails(vault, monkeypatch):
    folder = make_feed_sub(vault, "writer", ["甲"], ["丙"])
    monkeypatch.setattr(sf, "run", mock.Mock(side_effect=RuntimeError("认系列坏了")))
    res = sf.after_batch({"folder": folder, "name": "Writer"}, 1, None)
    assert [c["name"] for c in res["created"]] == ["Writer 付费文章"]
    # 反过来：付费这条出错，标题系列照跑
    folder2 = make_feed_sub(vault, "other", ["甲"], ["丙"])
    monkeypatch.undo()
    monkeypatch.setattr(sf, "run_paid", mock.Mock(side_effect=RuntimeError("付费坏了")))
    ran = mock.Mock(return_value={"created": [{"rule_id": "x", "name": "n", "count": 3}], "suggested": [], "asked": 1, "error": ""})
    monkeypatch.setattr(sf, "run", ran)
    res = sf.after_batch({"folder": folder2, "name": "Other"}, 1, None)
    assert ran.called and res["created"][0]["name"] == "n"


def test_strip_paid_tail_only_strips_read_more_to_self():
    assert sources.strip_paid_tail(paid_html(), URL) == BODY
    for html in (BODY + "<p>Last paragraph of the post.</p>",
                 BODY + READ_MORE.format(u="https://writer.substack.com/p/other"),
                 BODY + f'<p>See <a href="{URL}">Read more</a> inside.</p>',
                 BODY + '<p><a href="https://writer.substack.com/subscribe">Subscribe now</a></p>'):
        assert sources.strip_paid_tail(html, URL) == html


def test_is_paid_nfc_vs_nfd_file_name(vault):
    import unicodedata
    folder = make_feed_sub(vault, "writer", [], ["丙"])
    name = unicodedata.normalize("NFD", "20261120_Café.md")
    lines = ["---", 'title: "Café"', 'source: "writer"', 'url: "https://w/p/9"', "published: 2026-11-20", "clipped: 2026-11-20",
             'tldr: "x"', "paid: true", "---", "", "# Café", "", "## 正文", "", "正文" * 40, ""]
    with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    lib = tag_organize._library(vault)
    got = {e["title"]: e["paid"] for e in lib["entries"]}
    assert got["Café"] is True and got["丙"] is False
